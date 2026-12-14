"""Notifications page: "Mark read" buttons - accessible name contains the visible text (WCAG 2.5.3; fix, Dec 2026).

axe-core 4.14 reported `label-content-name-mismatch`: the button showed "Mark read" but its `aria-label` was
"Mark "<title>" as read". Fix: no `aria-label`; the visible words come first and the notification title follows as
visually-hidden text ("Mark read: <title>"). On phones the words are visually hidden (not `display: none`) so the
icon-only button keeps the same name. The browser side (Chromium accessible name, axe-core) was checked with Playwright.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from apps.notifications.models import Notification

User = get_user_model()


class MarkReadButtonTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("tm", email="tm@example.test", password="Str0ng-Test-Pass!")
        self.user.groups.add(Group.objects.get(name="Ticket Manager"))
        self.note = Notification.objects.create(recipient=self.user, title="Ticket TKT-1 was assigned to you")
        self.client.force_login(self.user)

    def button(self):
        html = self.client.get(reverse("notifications:list")).content.decode()
        m = re.search(r'<form method="post" action="%s">.*?(<button.*?</button>)' % re.escape(
            reverse("notifications:read", args=[self.note.pk])), html, re.S)
        self.assertIsNotNone(m)
        return m.group(1)

    def test_name_starts_with_the_visible_words(self):
        button = self.button()
        self.assertNotIn("aria-label", button)
        self.assertIn('<span class="tv-label-sm-up"> Mark read</span>'
                      '<span class="visually-hidden">: Ticket TKT-1 was assigned to you</span>', button)
        self.assertIn('<i class="icon-check" aria-hidden="true"></i>', button)

    def test_title_is_escaped(self):
        self.note.title = 'Say "hi" <b>now</b>'
        self.note.save()
        button = self.button()
        self.assertIn(": Say &quot;hi&quot; &lt;b&gt;now&lt;/b&gt;</span>", button)

    def test_read_notifications_have_no_button(self):
        self.note.is_read = True
        self.note.save()
        html = self.client.get(reverse("notifications:list")).content.decode()
        self.assertNotIn(reverse("notifications:read", args=[self.note.pk]), html)

    def test_button_still_marks_read(self):
        self.client.post(reverse("notifications:read", args=[self.note.pk]))
        self.note.refresh_from_db()
        self.assertTrue(self.note.is_read)

    def test_phone_css_hides_visually_not_display_none(self):
        css = (Path(settings.BASE_DIR) / "static/css/app.css").read_text(encoding="utf-8")
        block = css[css.index("@media (max-width: 575.98px) {\n  .tv-label-sm-up"):]
        body = block[block.index("{", block.index(".tv-label-sm-up")) + 1:block.index("}")]
        self.assertIn("clip: rect(0, 0, 0, 0)", body)
        self.assertNotIn("display: none", body)
