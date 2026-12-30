"""UI polish phase 3 (Dec 2026): lists - no cut-off columns, page scroll with a sticky header, floating bulk bar.

Behaviour and look were checked in a real browser at twelve window sizes - see POST_PHASE_10_CHANGES section 64.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.core.paginator import Paginator
from django.urls import reverse

from apps.accounts.models import Department
from apps.tickets import services as ticket_services
from apps.tickets.models import Category, Ticket
from apps.vendors.models import Vendor

from .test_ui_refinement_phase1 import CSS

BASE = Path(settings.BASE_DIR)
JS = (BASE / "static" / "js" / "app.js").read_text(encoding="utf-8")


def template(name):
    return (BASE / "templates" / name).read_text(encoding="utf-8")


class ListCssTests(SimpleTestCase):
    def test_wide_lists_have_fixed_columns(self):
        self.assertIn(".tv-table-fit { table-layout: fixed; }", CSS)
        for name in ("tickets/ticket_list.html", "incidents/incident_list.html"):
            self.assertIn("tv-table-fit", template(name))

    def test_every_width_class_exists(self):
        used = set()
        for path in (BASE / "templates").rglob("*.html"):
            used |= set(re.findall(r"tv-(?:from|until)-\d+|tv-c-[a-z]+", path.read_text(encoding="utf-8")))
        self.assertTrue(used)
        for name in used:
            self.assertIn(f".{name} {{", CSS, name)

    def test_hidden_columns_have_their_fact_elsewhere(self):
        # assignee, date, requester, vendor / owner, duration, vendor: a .tv-from-N column needs a .tv-until-N twin
        for name in ("tickets/ticket_list.html", "incidents/incident_list.html"):
            text = template(name)
            for width in set(re.findall(r"tv-from-(\d+)", text)):
                self.assertIn(f"tv-until-{width}", text, name)

    def test_page_scrolls_and_header_sticks(self):
        self.assertNotIn("max-height: calc(100vh - 260px)", CSS)
        self.assertIn(".tv-table-sticky.tv-fits thead th { top: var(--tv-topbar-height); }", CSS)
        self.assertIn('box.classList.toggle("tv-fits", fits);', JS)
        self.assertIn("html:has(.tv-fits) { scroll-padding-top:", CSS)

    def test_bulk_bar_floats_without_a_transform(self):
        rule = re.search(r"\n\.tv-bulk-active \{([^}]*)\}", CSS).group(1)
        self.assertIn("position: fixed;", rule)
        self.assertNotIn("transform", rule)
        self.assertNotIn("backdrop-filter", rule)
        self.assertIn("html:has(.tv-bulk-active) { scroll-padding-bottom:", CSS)

    def test_idle_bulk_bar_stays_readable_for_screen_readers(self):
        rule = re.search(r"\n\.tv-bulk\.tv-bulk-ready:not\(\.tv-bulk-active\) \{([^}]*)\}", CSS).group(1)
        self.assertIn("clip-path: inset(50%);", rule)
        self.assertNotIn("display: none", rule)

    def test_subcategories_are_indented(self):
        self.assertIn(".tv-table .tv-cat-child > .tv-col-main { padding-left:", CSS)


class TableFootTests(SimpleTestCase):
    def foot(self, count, **extra):
        page = Paginator(range(count), 25).get_page(1)
        return render_to_string("components/table_foot.html", {
            "page_obj": page, "page_sizes": [25], "per_page": 25, "noun": "entry", "request": RequestFactory().get("/"), **extra})

    def test_irregular_plural(self):
        self.assertIn("3 entries<", self.foot(3, plural="entries"))
        self.assertIn("1 entry<", self.foot(1, plural="entries"))
        self.assertIn('noun="entry" plural="entries"', template("audit_logs/auditlog_list.html"))

    def test_regular_plural_unchanged(self):
        self.assertIn("2 vendors<", self.foot(2, noun="vendor"))
        self.assertIn("1 vendor<", self.foot(1, noun="vendor"))


class TicketListFactsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.vendor = Vendor.objects.create(name="Example Systems")
        cls.manager = User.objects.create_user("p3l.manager", password="x-Pass-1234")
        cls.manager.groups.add(Group.objects.get(name="Ticket Manager"))
        cls.requester = User.objects.create_user("p3l.requester", password="x-Pass-1234", first_name="Rana", last_name="Example")
        cls.support = User.objects.create_user("p3l.support", password="x-Pass-1234", first_name="Sami", last_name="Example")
        cls.support.groups.add(Group.objects.get(name="Support Staff"))
        cls.vendor_user = User.objects.create_user("p3l.vendor", password="x-Pass-1234", first_name="Vera", last_name="Example", vendor=cls.vendor)
        cls.ticket = ticket_services.create_ticket(actor=cls.requester, requester=cls.requester, title="Example ticket", description="Example.",
                                                   category=Category.objects.create(name="Example Category"))

    def row(self, **changes):
        Ticket.objects.filter(pk=self.ticket.pk).update(**changes)
        self.client.force_login(self.manager)
        html = self.client.get(reverse("tickets:ticket_list")).content.decode()
        return html[html.index("<tbody>"):html.index("</tbody>")]

    def test_all_columns_from_tablet_size_on(self):
        """Owner decisions of 29 Dec 2026: the requester has its column at every width; Ticket, Status, Priority, SLA,
        Assignee, Requester and Created are all shown from 768 px (tablet) on. Only Vendor waits for 1650 px."""
        row = self.row()
        self.assertIn('<td class="tv-cell-requester"><span class="tv-stack-label">Requester</span>'
                      '<div class="small tv-requester-name">Rana Example</div>', row)
        self.assertNotIn("from Rana Example", row)
        html = self.client.get(reverse("tickets:ticket_list")).content.decode()
        head = html[html.index("<thead>"):html.index("</thead>")]
        classes = {re.sub(r"<[^>]+>", "", text).strip(): cls for cls, text in re.findall(r'<th scope="col"[^>]*?class="([^"]*)"[^>]*>(.*?)</th>', head, re.S)}
        self.assertEqual(classes["Requester"], "tv-c-who")
        for label in ("SLA · due", "Assignee", "Created"):
            self.assertIn("d-none d-md-table-cell", classes[label], label)
        self.assertEqual([label for label, cls in classes.items() if "tv-from-" in cls], ["Vendor"])
        self.assertIn('<div class="tv-row-meta d-md-none">', row)  # phones only: nothing is shown twice
        self.assertIn('<span class="tv-only-sm tv-prio', row)

    def test_three_steps_of_tighter_columns(self):
        """Fixed widths of each step leave the title at least 110 px at the narrowest window of that step."""
        for step, card in (("(min-width: 768px) and (max-width: 1439.98px)", 1340 - 256 - 48),
                           ("(min-width: 768px) and (max-width: 1339.98px)", 1200 - 256 - 48), ("(min-width: 768px) and (max-width: 1199.98px)", 992 - 256 - 20)):
            block = CSS[CSS.index(f"@media {step} {{\n  .tv-tickets"):]
            block = block[:block.index("\n}\n")]
            used = sum(int(re.search(rf"\.tv-c-{name} {{ width: (\d+)px", block).group(1)) for name in ("status", "prio", "sla", "person", "who", "date"))
            self.assertGreaterEqual(card - used - 96, 110, step)  # 96 = check box and menu columns at their widest

    def test_vendor_under_a_staff_assignee(self):
        self.assertRegex(self.row(vendor=self.vendor, assignee=self.support), r'tv-until-1650" title="Vendor: Example Systems">')

    def test_vendor_not_repeated_for_its_own_user(self):
        row = self.row(vendor=self.vendor, assignee=self.vendor_user)
        self.assertNotIn("tv-until-1650", row)
        self.assertIn(">Example Systems</span>", row)

    def test_no_vendor_line_without_a_vendor(self):
        self.assertNotIn("tv-until-1650", self.row(vendor=None, assignee=None))

    def test_long_names_are_escaped_in_titles(self):
        get_user_model().objects.filter(pk=self.requester.pk).update(first_name='R"><b>x', last_name="")
        self.assertNotIn("<b>x", self.row())

    def test_department_code_once(self):
        Department.objects.create(name="Example Department", code="EXD")
        admin = get_user_model().objects.create_superuser("p3l.admin", password="x-Pass-1234")
        self.client.force_login(admin)
        html = self.client.get(reverse("accounts:department_list")).content.decode()
        self.assertEqual(html.count(">EXD<"), 1)
