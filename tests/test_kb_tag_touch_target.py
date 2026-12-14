"""QA-BUG-002 (Stage 2, Dec 2026): on touch screens, knowledge base tag links had a 40 px height but no minimum width,
so short tags ("qa" 32 px, "erp" 37 px) were narrower than the project's 40 x 40 px touch target. The touch block now
gives tag links min-width 40px with centred text. Desktop (mouse) tags and the dashboard pipeline legend are unchanged.
Browser retest (7 roles x 375/768/1024/1440 x light/dark) is recorded in docs/qa/QA_BUG_REPORT.md.
"""
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

CSS = (Path(settings.BASE_DIR) / "static/css/app.css").read_text(encoding="utf-8")
TOUCH = CSS[CSS.rindex("@media (pointer: coarse) {"):]
RULE = ".tv-tag-link { min-width: 40px; justify-content: center; }"


class KbTagTouchTargetTests(SimpleTestCase):
    def test_touch_block_gives_tag_links_min_width(self):
        self.assertIn(RULE, TOUCH)

    def test_rule_only_in_the_touch_block(self):
        self.assertEqual(CSS.count(RULE), 1)
        self.assertNotIn(RULE, CSS[:CSS.rindex("@media (pointer: coarse) {")])

    def test_touch_block_is_still_last(self):
        self.assertEqual(TOUCH.rstrip()[-1], "}")
        self.assertNotIn("@media", TOUCH[len("@media (pointer: coarse) {"):])

    def test_shared_legend_line_unchanged(self):
        self.assertIn(".tv-pipeline-legend a, .tv-tag-link { display: inline-flex; align-items: center; min-height: 40px; }", TOUCH)

    def test_desktop_tag_rules_unchanged(self):
        self.assertIn(".tv-tag-link { text-decoration: none; }", CSS)
        tag = re.search(r"^\.tv-tag \{([^}]*)\}", CSS, re.M).group(1)
        self.assertIn("padding: 2px 8px", tag)
        self.assertNotIn("min-width", tag)
