"""QA-BUG-001 (Stage 2, Dec 2026): the time shown on an internal note used --tv-text-3 (#6b7280), which is 4.34:1 on the
amber note background #fef3c7 - below WCAG 1.4.3 (4.5:1 for 12 px text). Internal notes now use --tv-text-2 for that
time. Only the note timestamp changes; every other timestamp keeps --tv-text-3.
Browser retest (axe-core, 7 roles x 375/768/1024/1440 x light/dark) is recorded in docs/qa/QA_BUG_REPORT.md.
"""
import re
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

CSS = (Path(settings.BASE_DIR) / "static/css/app.css").read_text(encoding="utf-8")
NOTE_TIME = ".tv-stream-msg.is-note .tv-stream-time"


def theme_block(selector):
    start = CSS.index(selector + " {")
    return CSS[start:CSS.index("\n}", start)]


def token(block, name):
    return re.search(rf"{re.escape(name)}:\s*([^;]+);", block).group(1).strip()


def luminance(rgb):
    channels = [c / 255 for c in rgb]
    channels = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * channels[0] + 0.7152 * channels[1] + 0.0722 * channels[2]


def parse(colour):
    if colour.startswith("#"):
        return [int(colour[i:i + 2], 16) for i in (1, 3, 5)], 1.0
    parts = [float(x) for x in re.findall(r"[\d.]+", colour)]
    return parts[:3], parts[3] if len(parts) > 3 else 1.0


def blend(colour, under):
    rgb, alpha = parse(colour)
    return [alpha * c + (1 - alpha) * u for c, u in zip(rgb, under)]


def ratio(a, b):
    la, lb = luminance(a), luminance(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


class InternalNoteTimeContrastTests(SimpleTestCase):
    def test_note_time_rule_uses_the_darker_muted_token(self):
        rule = re.search(re.escape(NOTE_TIME) + r"\s*\{([^}]*)\}", CSS)
        self.assertIsNotNone(rule, "internal-note time rule missing")
        self.assertIn("color: var(--tv-text-2)", rule.group(1))

    def test_rule_comes_after_the_general_time_rule(self):
        self.assertGreater(CSS.index(NOTE_TIME + " {"), CSS.index(".tv-stream-time {"))

    def test_other_timestamps_are_unchanged(self):
        self.assertIn(".tv-stream-time { font-size: var(--tv-fs-xs); color: var(--tv-text-3);", CSS)
        self.assertEqual(CSS.count(".is-note .tv-stream-time"), 1)

    def test_contrast_meets_wcag_aa_in_both_themes(self):
        light = theme_block(':root, [data-bs-theme="light"]')
        dark = theme_block('[data-bs-theme="dark"]')
        for name, block in (("light", light), ("dark", dark)):
            surface = parse(token(block, "--tv-surface"))[0]
            note_bg = blend(token(block, "--tv-warning-soft"), surface)
            text = parse(token(block, "--tv-text-2"))[0]
            with self.subTest(theme=name):
                self.assertGreaterEqual(ratio(text, note_bg), 4.5)

    def test_old_colour_really_failed_in_light_theme(self):
        light = theme_block(':root, [data-bs-theme="light"]')
        note_bg = blend(token(light, "--tv-warning-soft"), [255, 255, 255])
        self.assertLess(ratio(parse(token(light, "--tv-text-3"))[0], note_bg), 4.5)

    def test_touch_block_still_last(self):
        self.assertGreater(CSS.rindex("@media (pointer: coarse) {"), CSS.index(NOTE_TIME))
