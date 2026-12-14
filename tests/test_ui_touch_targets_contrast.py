"""UI/UX Group 1 (Dec 2026): touch targets (audit H1), Bootstrap colour utilities in dark mode (H2), article heading
levels (L3).

H1: the design system promises 40 x 40 px targets on touch screens, but only sidebar links and icon buttons had it.
The `@media (pointer: coarse)` block at the end of app.css now covers every control; desktop sizes are unchanged.
H2: `.text-danger` used Bootstrap's fixed #dc3545 (3.91:1 on the dark surface); the text utilities and the
*-emphasis / *-subtle variables now follow the tokens.
L3: article headings rendered as h3/h4/h5 under the page h1 (skipped levels); they are now ranked from h2 with
size classes kb-h1/2/3 so articles look the same.
The browser side (Playwright, 127 page/role combinations x 375/768/1024/1440 x light/dark, axe-core 4.14.1) is
recorded in docs/phases/POST_PHASE_10_CHANGES.md section 15.
"""
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

from apps.knowledge_base.formatting import render_body

CSS = (Path(settings.BASE_DIR) / "static/css/app.css").read_text(encoding="utf-8")


def coarse_block():
    start = CSS.rindex("@media (pointer: coarse) {")
    return CSS[start:]


class TouchTargetTests(SimpleTestCase):
    def test_block_is_last_so_it_overrides_component_sizes(self):
        block = coarse_block()
        self.assertTrue(CSS.rstrip().endswith("}\n}") or CSS.rstrip().endswith("}"))
        self.assertNotIn("@media", block[1:])  # nothing after it
        self.assertIn("40 x 40 px", CSS[CSS.rindex("/* ---------- Touch screens"):])

    def test_every_control_type_is_covered(self):
        block = coarse_block()
        for selector in (".btn, .btn-sm", ".form-control, .form-select", ".tv-filterbar .form-control",
                         ".tv-page-size .form-select", ".page-link", ".tv-segmented a", ".tv-user-btn", ".tv-input-btn",
                         ".tv-file-act", ".tv-attach-remove", ".tv-day", ".tv-crumb-home", ".form-check",
                         ".tv-contact-links a", ".tv-feed-ticket", ".tv-pipeline-legend a", ".tv-table th a",
                         ".tv-icon-btn", ".tv-search input"):
            self.assertIn(selector, block, selector)
        self.assertIn("min-height: 40px; min-width: 40px", block)
        # nothing below 40 px - except the filter chip itself: its remove link (the target) gets the 40 px area
        without_chip = block.replace(".tv-chip { height: 32px; }", "")
        self.assertNotRegex(without_chip, r"(min-)?height: (1\d|2\d|3\d)px")
        self.assertIn(".tv-chip a { display: inline-flex; align-items: center; justify-content: center; min-width: 40px; min-height: 40px;", block)

    def test_desktop_sizes_unchanged(self):
        before_block = CSS[:CSS.rindex("/* ---------- Touch screens")]
        self.assertIn("--bs-btn-padding-y: 7px", before_block)  # 36 px buttons on desktop
        # visual refinement phase 1 (Dec 2026): the 32 px comes from the compact control token instead of a literal
        self.assertIn("--tv-control-h-sm: 32px;", before_block)
        self.assertIn(".tv-filterbar .form-control, .tv-filterbar .form-select { min-height: var(--tv-control-h-sm)", before_block)

    def test_top_bar_icon_buttons_do_not_shrink(self):
        self.assertRegex(CSS, r"\.tv-icon-btn \{ position: relative; flex-shrink: 0;")


class ColourBridgeTests(SimpleTestCase):
    def test_text_utilities_use_tokens(self):
        for name in ("danger", "success", "warning", "info"):
            self.assertIn(f".text-{name} {{ color: var(--tv-{name}-text) !important; }}", CSS)
            self.assertIn(f"--bs-{name}-text-emphasis: var(--tv-{name}-text);", CSS)
            self.assertIn(f"--bs-{name}-bg-subtle: var(--tv-{name}-soft);", CSS)
        self.assertIn(".text-primary { color: var(--tv-primary-text) !important; }", CSS)

    def test_dark_tokens_meet_contrast_on_dark_surfaces(self):
        dark = CSS[CSS.index('[data-bs-theme="dark"] {'):]

        def token(name):
            return re.search(rf"--tv-{name}:\s*(#[0-9a-fA-F]{{6}})", dark).group(1)

        def lum(hexcol):
            rgb = [int(hexcol[i:i + 2], 16) / 255 for i in (1, 3, 5)]
            c = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in rgb]
            return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]

        def ratio(a, b):
            la, lb = sorted((lum(a), lum(b)), reverse=True)
            return (la + 0.05) / (lb + 0.05)
        surface = token("surface")
        for name in ("danger-text", "success-text", "warning-text", "info-text", "primary-text"):
            self.assertGreaterEqual(ratio(token(name), surface), 4.5, name)
        self.assertLess(ratio("#dc3545", surface), 4.5)  # the old Bootstrap red failed


class ArticleHeadingTests(SimpleTestCase):
    def test_top_level_is_h2_whatever_the_author_uses(self):
        self.assertIn('<h2 class="kb-h2">Steps</h2>', render_body("## Steps\ntext"))
        self.assertIn('<h2 class="kb-h1">Steps</h2>', render_body("# Steps\ntext"))
        self.assertIn('<h2 class="kb-h3">Steps</h2>', render_body("### Steps\ntext"))

    def test_levels_follow_the_outline(self):
        html = render_body("## Before you start\n### Check\n## Steps\n### One")
        self.assertEqual(re.findall(r"<(h\d) class=\"(kb-h\d)\"", html),
                         [("h2", "kb-h2"), ("h3", "kb-h3"), ("h2", "kb-h2"), ("h3", "kb-h3")])

    def test_headings_inside_code_blocks_do_not_count(self):
        html = render_body("```\n# not a heading\n```\n## Real")
        self.assertIn('<h2 class="kb-h2">Real</h2>', html)
        self.assertIn("# not a heading", html)

    def test_size_classes_keep_the_old_look(self):
        for cls, size in (("kb-h1", "--tv-fs-lg"), ("kb-h2", "--tv-fs-md"), ("kb-h3", "--tv-fs-base")):
            self.assertRegex(CSS, rf"\.kb-body \.{cls} {{ font-size: var\({size}\)")

    def test_no_raw_html(self):
        self.assertIn("&lt;script&gt;", render_body("## <script>x</script>"))
