"""Visual refinement phase 5 (Dec 2026): final consistency pass.

Guards for what the whole-app sweep fixed (docs/UI_UX_IMPLEMENTATION_REPORT.md, "Phase 5"): inputs as tall as the buttons beside
them, the internal-note reply button with AA contrast, one muted placeholder for "no value", one primary action per area, no
duplicate or overridden rules left from earlier phases, decorative icons hidden from screen readers.
"""
import re
from pathlib import Path

from django.conf import settings
from django.template import Context, Template
from django.test import SimpleTestCase

from apps.dashboard.templatetags.shell_tags import or_dash

BASE = Path(settings.BASE_DIR)
CSS = (BASE / "static/css/app.css").read_text(encoding="utf-8")
TEMPLATES = BASE / "templates"


def luminance(hex_colour):
    channels = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    channels = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def ratio(a, b):
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def top_level_selectors(css):
    """Selectors of top-level rules (not inside @media/@supports/@keyframes), comments removed."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    depth, buf, found = 0, "", []
    for ch in css:
        if ch == "{":
            if depth == 0:
                found.append(buf.strip())
            depth += 1
            buf = ""
        elif ch == "}":
            depth -= 1
            buf = ""
        elif ch == ";" and depth == 0:
            buf = ""
        else:
            buf += ch
    return [s for s in found if not s.startswith("@")]


class ControlSizeTests(SimpleTestCase):
    def test_inputs_match_button_height(self):
        rule = CSS[CSS.index(".form-control, .form-select { font-size: var(--tv-fs-base);"):]
        rule = rule[:rule.index("}")]
        # 14 px x 1.5 line + 2 x 6 px padding + 2 x 1 px border = 35 px -> the 36 px min-height decides, like .btn
        self.assertIn("min-height: var(--tv-control-h); padding: 6px 12px;", rule)
        self.assertTrue("--tv-control-height: 36px;" in CSS and "--tv-control-h: var(--tv-control-height);" in CSS)

    def test_code_on_the_type_scale(self):
        self.assertIn("code { color: var(--tv-primary-text); font-size: var(--tv-fs-sm); }", CSS)

    def test_kb_hero_uses_the_card_radius(self):
        rule = CSS[CSS.index(".tv-kb-hero {"):]
        self.assertIn("border-radius: var(--tv-radius-card);", rule[:rule.index("}")])


class NoteButtonContrastTests(SimpleTestCase):
    def test_white_text_meets_aa(self):
        self.assertIn("--tv-warning-solid: #b45309; --tv-warning-solid-hover: #92400e;", CSS)
        self.assertGreaterEqual(ratio("#ffffff", "#b45309"), 4.5)
        self.assertGreaterEqual(ratio("#ffffff", "#92400e"), 4.5)
        rule = CSS[CSS.index(".tv-composer.is-note .btn-primary {"):]
        rule = rule[:rule.index("}")]
        self.assertIn("--bs-btn-bg: var(--tv-warning-solid);", rule)
        self.assertNotIn("var(--tv-warning);", rule)  # amber-600 with white text was 3.2:1 (2.2:1 in dark)


class PlaceholderTests(SimpleTestCase):
    def test_filter(self):
        self.assertEqual(or_dash(""), '<span class="text-secondary">—</span>')
        self.assertEqual(or_dash(None), '<span class="text-secondary">—</span>')
        self.assertEqual(or_dash("<b>x</b>"), "&lt;b&gt;x&lt;/b&gt;")  # values stay escaped
        html = Template("{% load shell_tags %}{{ v|or_dash }}").render(Context({"v": "10.0.0.1"}))
        self.assertEqual(html, "10.0.0.1")

    def test_no_unstyled_dash_defaults_left(self):
        for path in TEMPLATES.rglob("*.html"):
            self.assertNotIn('default:"—"', path.read_text(encoding="utf-8"), path.name)


class PrimaryActionTests(SimpleTestCase):
    def test_secondary_actions_are_not_primary(self):
        report = (TEMPLATES / "reports/report.html").read_text(encoding="utf-8")
        self.assertIn('class="btn btn-outline-secondary dropdown-toggle" type="button" data-bs-toggle="dropdown" aria-expanded="false"><i class="icon-download"', report)
        for name in ("tickets/ticket_detail.html", "incidents/incident_detail.html"):
            text = (TEMPLATES / name).read_text(encoding="utf-8")
            self.assertIn('<button class="btn btn-outline-primary btn-sm" type="submit">Update status</button>', text)


class CssHygieneTests(SimpleTestCase):
    def test_no_duplicate_rules_from_the_refinement(self):
        selectors = top_level_selectors(CSS)
        for selector in (".tv-form-section-title", ".tv-anchor", ".tv-toast-area", ".tv-user-btn", ".tv-composer-bar", ".pagination", ".tv-kpi"):
            self.assertEqual(selectors.count(selector), 1, selector)

    def test_touch_block_still_last(self):
        tail = CSS[CSS.rindex("@media (pointer: coarse) {"):]
        self.assertNotIn("\n.", tail.split("\n}\n", 1)[1] if "\n}\n" in tail else "")


class IconTests(SimpleTestCase):
    def test_decorative_icons_hidden(self):
        for path in TEMPLATES.rglob("*.html"):
            text = path.read_text(encoding="utf-8")
            for icon in re.finditer(r'<i class="icon-[^"]*"[^>]*>', text):
                before = text[max(0, icon.start() - 200):icon.start()]
                parent_hidden = re.search(r'<[a-z]+[^<>]*aria-hidden="true"[^<>]*>\s*$', before) is not None
                self.assertTrue('aria-hidden="true"' in icon.group(0) or parent_hidden, f"{path.name}: {icon.group(0)}")
