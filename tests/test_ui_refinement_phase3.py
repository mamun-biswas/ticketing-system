"""Visual refinement phase 3 (Dec 2026): forms and data tables.

Structure checks for what was verified in the browser (docs/UI_UX_IMPLEMENTATION_REPORT.md, "Phase 3"): table headers without a
grey band, two-line ticket/incident rows, selected-row accent, quiet row-action buttons, numbered pagination, the bulk bar's
fields shown only while rows are selected (script only - without it they stay), secondary filter buttons, a sticky form
action bar that never hides the focused field, and the error summary's standard focus ring.
"""
import re
from pathlib import Path
from types import SimpleNamespace

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.template.loader import render_to_string
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.urls import reverse

from apps.dashboard.templatetags.shell_tags import page_window

BASE = Path(settings.BASE_DIR)
CSS = (BASE / "static/css/app.css").read_text(encoding="utf-8")
JS = (BASE / "static/js/app.js").read_text(encoding="utf-8")
TEMPLATES = BASE / "templates"


def page(number, pages):
    return SimpleNamespace(number=number, paginator=SimpleNamespace(num_pages=pages))


class PageWindowTests(SimpleTestCase):
    def test_windows(self):
        self.assertEqual(page_window(page(1, 1)), [1])
        self.assertEqual(page_window(page(2, 4)), [1, 2, 3, 4])
        self.assertEqual(page_window(page(1, 9)), [1, 2, None, 9])
        self.assertEqual(page_window(page(5, 9)), [1, None, 4, 5, 6, None, 9])
        self.assertEqual(page_window(page(9, 9)), [1, None, 8, 9])
        self.assertEqual(page_window(page(4, 9)), [1, 2, 3, 4, 5, None, 9])  # no gap that hides a single page

    def test_never_more_than_seven_entries(self):
        for pages in range(1, 40):
            for n in range(1, pages + 1):
                window = page_window(page(n, pages))
                self.assertLessEqual(len(window), 7)
                self.assertIn(n, window)
                self.assertEqual(window[0], 1)
                self.assertEqual(window[-1], pages)

    def test_bad_input(self):
        self.assertEqual(page_window(None), [])


class PaginationTemplateTests(SimpleTestCase):
    def render(self, number, pages, target=""):
        class Page:
            has_previous, has_next = number > 1, number < pages
            start_index, end_index = (number - 1) * 10 + 1, number * 10

            def previous_page_number(self):
                return number - 1

            def next_page_number(self):
                return number + 1
        Page.number = number
        Page.paginator = type("P", (), {"num_pages": pages, "count": pages * 10})()
        return render_to_string("components/pagination.html", {"page_obj": Page(), "querystring": "q=x", "target": target},
                                RequestFactory().get("/"))

    def test_numbers_current_and_gaps(self):
        html = self.render(5, 9)
        self.assertIn('href="?q=x&page=4" aria-label="Page 4"', html)
        self.assertIn('href="?q=x&page=9" aria-label="Page 9"', html)
        self.assertNotIn('aria-label="Page 3"', html)
        self.assertEqual(html.count('tv-page-gap'), 2)
        current = re.search(r'<li class="page-item active" aria-current="page">(.*?)</li>', html).group(1)
        self.assertIn('<span class="visually-hidden">Page </span>5<span class="visually-hidden"> of 9</span>', current)
        self.assertIn('aria-label="Previous page"', html)
        self.assertIn('aria-label="Next page"', html)

    def test_number_links_dim_the_table(self):
        html = self.render(2, 3, "#t")
        self.assertIn('aria-label="Page 1" data-loading-link="#t"', html)


class TableCssTests(SimpleTestCase):
    def test_header_without_band(self):
        rule = CSS[CSS.index(".table > thead > tr > th, .tv-table th {"):]
        rule = rule[:rule.index("}")]
        self.assertIn("background: var(--tv-surface);", rule)
        self.assertIn("font-size: var(--tv-fs-xs);", rule)
        self.assertIn("color: var(--tv-text-2);", rule)

    def test_rows(self):
        self.assertIn(".tv-row-ref { display: flex;", CSS)
        self.assertIn(".tv-row-cat { min-width: 0; overflow: hidden; text-overflow: ellipsis;", CSS)
        self.assertIn(".tv-table tr.tv-row-selected > td:first-child { box-shadow: inset 2px 0 0 var(--tv-primary); }", CSS)
        quiet = CSS[CSS.index("@media (hover: hover) and (pointer: fine) {\n  .tv-col-actions .btn-ghost"):]
        self.assertIn("tr:hover > .tv-col-actions .btn-ghost", quiet[:400])
        self.assertIn('[aria-expanded="true"]', quiet[:400])

    def test_pagination(self):
        self.assertIn("min-width: var(--tv-control-h-sm); height: var(--tv-control-h-sm);", CSS)
        self.assertIn(".pagination .page-item.active > .page-link { border-color: var(--tv-primary); }", CSS)
        self.assertIn("@media (max-width: 575.98px) { .pagination .tv-page-num, .pagination .tv-page-gap { display: none; } }", CSS)
        touch = CSS[CSS.rindex("@media (pointer: coarse) {"):]
        # 40 x 40 on touch: the touch rule must be at least as specific as the 32 px page-button rule
        self.assertIn(".page-link, .pagination .page-link { display: inline-flex; align-items: center; justify-content: center; min-width: 40px; min-height: 40px; }", touch)

    def test_bulk_bar_compact_only_with_script(self):
        self.assertIn('form.classList.add("tv-bulk-ready");', JS)
        self.assertIn(".tv-bulk.tv-bulk-ready:not(.tv-bulk-active) .tv-bulk-fields { display: none; }", CSS)
        self.assertNotIn(".tv-bulk:not(.tv-bulk-active) .tv-bulk-fields", CSS)  # never hidden without the script

    def test_empty_state(self):
        self.assertIn(".tv-empty-icon { width: 48px; height: 48px;", CSS)
        self.assertIn(".tv-empty-title { font-size: var(--tv-fs-md);", CSS)


class FormCssTests(SimpleTestCase):
    def test_sticky_actions_and_focus_not_obscured(self):
        block = CSS[CSS.index("@media (min-width: 992px) {\n  .tv-form-actions { position: sticky; bottom: 0;"):]
        self.assertIn("html:has(.tv-form-actions) { scroll-padding-bottom:", block[:400])

    def test_error_summary_ring(self):
        self.assertIn(".tv-error-summary:focus, .tv-error-summary:focus-visible { outline: 2px solid var(--tv-danger); outline-offset: 2px; box-shadow: none; }", CSS)


class TemplateTests(SimpleTestCase):
    def test_filter_buttons_are_secondary(self):
        for path in TEMPLATES.rglob("*.html"):
            text = path.read_text(encoding="utf-8")
            for bar in re.findall(r'<form[^>]*class="tv-filterbar[^"]*".*?</form>', text, re.S):
                self.assertNotIn('class="btn btn-sm btn-primary" type="submit"><span class="spinner-border', bar, path.name)

    def test_lists_use_the_reference_line(self):
        for name in ("tickets/ticket_list.html", "incidents/incident_list.html"):
            text = (TEMPLATES / name).read_text(encoding="utf-8")
            self.assertIn('<div class="tv-row-ref"><span class="tv-ref">', text)

    def test_pagination_comment_is_a_block_comment(self):
        # a multi-line {# #} is not a comment in Django: the usage example would run (the template included itself)
        text = (TEMPLATES / "components/pagination.html").read_text(encoding="utf-8")
        self.assertTrue(text.startswith("{% comment %}"))


class TicketListPageTests(TestCase):
    def test_rows_and_bulk_bar(self):
        from apps.tickets import services as ts
        from apps.tickets.models import Category as TicketCategory
        user = get_user_model().objects.create_user("p3.manager", password="x-Pass-1234")
        user.groups.add(Group.objects.get(name="Ticket Manager"))
        cat = TicketCategory.objects.create(name="Example Category")
        for i in range(12):
            ts.create_ticket(actor=user, requester=user, title=f"Example ticket {i}", description="Example.", category=cat)
        self.client.force_login(user)
        html = self.client.get(reverse("tickets:ticket_list") + "?per_page=10").content.decode()
        self.assertIn('<span class="tv-row-cat">Example Category</span>', html)
        self.assertIn('aria-label="Page 2"', html)
        self.assertIn('data-bulk-form', html)
        self.assertIn('id="bulkAction"', html)  # the fields stay in the page (hidden only by the script's class)
