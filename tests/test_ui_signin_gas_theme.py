"""Sign-in page in a gas theme (owner requests 25 Dec 2026): the flame of a gas burner, the form on a card.

Look and behaviour were checked in a real browser - see POST_PHASE_10_CHANGES sections 69 and 70.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.staticfiles import finders
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from PIL import Image

from .test_ui_refinement_phase1 import CSS

WIDE, TALL = "img/signin-flame.webp", "img/signin-flame-tall.webp"


def luminance(colour):
    parts = [int(colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    r, g, b = (c / 12.92 if c <= .03928 else ((c + .055) / 1.055) ** 2.4 for c in parts)
    return .2126 * r + .7152 * g + .0722 * b


class GasThemeFilesTests(SimpleTestCase):
    def test_pictures_are_small_and_have_the_expected_shape(self):
        for name, size in ((WIDE, (2400, 1350)), (TALL, (1200, 1350))):
            path = Path(finders.find(name))
            self.assertLess(path.stat().st_size, 120_000, name)  # the page must open quickly on slow lines
            with Image.open(path) as picture:
                self.assertEqual((picture.format, picture.size), ("WEBP", size), name)

    def test_text_stands_on_a_dark_part_of_the_picture(self):
        with Image.open(finders.find(WIDE)) as picture:
            area = picture.convert("L").crop((0, 0, 1000, 560))  # name, headline and sentence
            self.assertLess(area.getextrema()[1], 70)

    def test_button_is_readable_and_its_blue_stays_on_this_page(self):
        for selector in ('\n.tv-stub-form-inner {', '[data-bs-theme="dark"] .tv-stub-form-inner {'):
            block = CSS[CSS.index(selector):]
            block = block[:block.index("}")]
            for token in ("--tv-primary", "--tv-primary-solid-hover", "--tv-primary-solid-active"):
                colour = re.search(re.escape(token) + r": (#[0-9a-f]{6})", block).group(1)
                self.assertGreaterEqual(1.05 / (luminance(colour) + .05), 4.5, (selector, token))
        self.assertIn("  --tv-primary: #4f46e5;", CSS)  # the app itself keeps its colour


class GasThemePageTests(TestCase):
    def test_page(self):
        html = self.client.get(reverse("accounts:login")).content.decode()
        self.assertIn(f'src="{settings.STATIC_URL}{WIDE}" alt=""', html)  # decorative
        self.assertIn(f'srcset="{settings.STATIC_URL}{TALL}"', html)
        self.assertIn(settings.APP_NAME, html)
        self.assertIn(settings.ORG_NAME, html)
        self.assertEqual(html.count("Every sign-in is recorded."), 1)
        self.assertGreater(html.index("Every sign-in is recorded."), html.index("</form>"))  # beside the form: phones show it too
