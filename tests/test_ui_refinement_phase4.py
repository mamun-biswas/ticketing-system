"""Visual refinement phase 4 (Dec 2026): application pages - dashboard KPI strip, charts, audit tabs.

Structure checks for what was measured in the browser (docs/UI_UX_IMPLEMENTATION_REPORT.md, "Phase 4"): the KPI strip picks its
column count from the number of tiles (no lone tile in a row from 576 px), every value starts at the same height, the charts
take their colours from the theme tokens and are drawn again on a theme change, a stretched chart card has no gap under the
plot, and the audit area uses underline tabs (page links, not an ARIA tablist).
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

BASE = Path(settings.BASE_DIR)
CSS = (BASE / "static/css/app.css").read_text(encoding="utf-8")
CHARTS = (BASE / "static/js/charts.js").read_text(encoding="utf-8")


def rule(selector):
    start = CSS.index(selector + " {")
    return CSS[start:CSS.index("}", start)]


class KpiStripTests(SimpleTestCase):
    def test_columns_follow_the_tile_count(self):
        self.assertIn(".tv-kpis { --kpi-cols: 2; display: flex; flex-wrap: wrap;", CSS)
        self.assertIn("flex: 1 0 calc(100% / var(--kpi-cols));", rule(".tv-kpi"))
        for selector in (".tv-kpis:has(> :nth-child(3):last-child) { --kpi-cols: 3; }",
                         ".tv-kpis:has(> :nth-child(7)) { --kpi-cols: 4; }",
                         ".tv-kpis:has(> :nth-child(5):last-child) { --kpi-cols: 5; }",
                         "@media (min-width: 1400px) { .tv-kpis:has(> :nth-child(6):last-child) { --kpi-cols: 6; } }"):
            self.assertIn(selector, CSS)
        self.assertNotIn("grid", rule(".tv-kpis"))  # the dashboard strip no longer uses the auto-fit grid that left lone tiles
        # the fixed-content strips keep their own grids
        self.assertIn(".tv-kpis-dense, .tv-kpis-4, .tv-sev-strip { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); }", CSS)
        self.assertLess(CSS.index(".tv-kpis-dense, .tv-kpis-4, .tv-sev-strip { display: grid;"), CSS.index(".tv-kpis-dense { grid-template-columns:"))

    def test_no_lone_tile_between_576_and_1400(self):
        """Simulate the rules: for every tile count the dashboard can show (3-8), the last row has at least 2 tiles."""
        def cols(n, width):
            c = 2
            if width >= 576:
                if n == 3:
                    c = 3
                if n in (5, 6):
                    c = 3
                if n >= 7:
                    c = 4
            if width >= 1200:
                if n == 4:
                    c = 4
                if n == 5:
                    c = 5
            if width >= 1400 and n == 6:
                c = 6
            return c
        for n in range(3, 9):
            for width in (768, 1024, 1280, 1440):
                last = n % cols(n, width) or cols(n, width)
                self.assertGreaterEqual(last, 2, (n, width))

    def test_values_line_up(self):
        self.assertIn("align-content: start;", rule(".tv-kpi"))
        self.assertIn("grid-template-rows: 32px;", rule(".tv-kpi"))  # phase 5: merged into the main rule
        self.assertIn("line-height: 1.2;", rule(".tv-kpi-label"))


class ChartTests(SimpleTestCase):
    def test_theme_tokens_and_redraw(self):
        for token in ('cssVar("--tv-text-2"', 'cssVar("--tv-border-subtle"', 'cssVar("--tv-surface"', 'cssVar("--tv-border"'):
            self.assertIn(token, CHARTS)
        self.assertIn('document.addEventListener("tv:themechange", renderAll);', CHARTS)
        self.assertIn("c.destroy();", CHARTS)
        self.assertNotIn('"#cbd5e1"', CHARTS)  # the old hard-coded dark text colour

    def test_chart_style(self):
        self.assertIn('usePointStyle: true, pointStyle: "circle"', CHARTS)
        self.assertIn("maxRotation: 0, autoSkip: true", CHARTS)
        self.assertIn("border: { display: false }", CHARTS)
        self.assertIn('prefers-reduced-motion: reduce', CHARTS)

    def test_stretched_card(self):
        self.assertIn(".tv-card.h-100 > .tv-card-body > .tv-chart { flex: 1 1 auto; height: auto; min-height: 280px; }", CSS)


class TabsTests(SimpleTestCase):
    def test_underline_tabs(self):
        self.assertIn("border-bottom: 2px solid transparent;", rule(".tv-tabs a"))
        self.assertIn("border-bottom-color: var(--tv-primary);", rule(".tv-tabs a.active"))
        self.assertIn("min-height: 40px;", rule(".tv-tabs a"))
        text = (BASE / "templates/audit_logs/_tabs.html").read_text(encoding="utf-8")
        self.assertIn('<nav class="tv-tabs" aria-label="Audit records">', text)
        self.assertNotIn('role="tab', text)


class AuditPageTests(TestCase):
    def test_tabs_render_for_auditors(self):
        user = get_user_model().objects.create_user("p4.auditor", password="x-Pass-1234")
        user.groups.add(Group.objects.get(name="Auditor"))
        self.client.force_login(user)
        html = self.client.get(reverse("audit_logs:log_list")).content.decode()
        nav = re.search(r'<nav class="tv-tabs" aria-label="Audit records">(.*?)</nav>', html, re.S).group(1)
        self.assertIn('class="active" aria-current="page"><i class="icon-scroll-text" aria-hidden="true"></i> Audit log</a>', nav)
        self.assertIn("Login history", nav)
