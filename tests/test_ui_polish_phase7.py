"""UI polish phase 7 (Dec 2026): final pass - sign-in, error pages, messages, plain names, one look on every page.

Look and behaviour were checked in a real browser - see POST_PHASE_10_CHANGES section 68.
"""
import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.template.loader import render_to_string
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.audit_logs.labels import record_type
from apps.audit_logs.models import AuditLog
from apps.common.context_processors import NEW_LABELS, SECTIONS
from apps.knowledge_base.models import KBArticle
from apps.sla.models import SLAPolicy
from apps.tickets.models import Ticket

from .test_ui_refinement_phase1 import CSS


def rule(selector):
    match = re.search(r"^\s*" + re.escape(selector) + r" \{([^}]*)\}", CSS, re.M)
    assert match, selector
    return match.group(1)


class FinalStyleTests(SimpleTestCase):
    def test_sign_in_is_a_plain_split_page(self):
        self.assertIn("grid-template-columns: var(--stub-split)", rule(".tv-stub"))
        self.assertNotIn("--notch", CSS)
        self.assertNotIn("tv-stub-in", CSS)  # no moving card: the form can be used at once

    def test_messages_are_light_in_both_themes(self):
        for kind in ("danger", "warning", "success", "info"):
            self.assertIn("var(--tv-surface)", rule(f".alert-{kind}"))
            self.assertIn("--bs-alert-color: var(--tv-text)", rule(f".alert-{kind}"))

    def test_names_in_the_phone_bar_end_with_dots(self):
        fixed = CSS.index(".tv-crumbs li:nth-child(2):not(:first-child):not(:last-child) { flex-shrink: 0; }")
        self.assertEqual(CSS.rindex("@media", 0, fixed), CSS.rindex("@media (min-width: 992px)", 0, fixed))

    def test_hidden_field_behind_a_menu_cannot_widen_the_page(self):
        self.assertIn("contain: paint", rule(".tv-ss-native"))  # Safari (WebKit): 49 px too wide at 1024 px without it

    def test_error_pages_carry_the_full_system_name(self):
        for name in ("400.html", "403_csrf.html", "500.html"):
            html = render_to_string(name)
            self.assertIn(f"<span>{settings.APP_NAME}</span>", html, name)
            self.assertIn(f"| {settings.APP_NAME}</title>", html, name)

    def test_every_new_label_belongs_to_a_section(self):
        for key, label in NEW_LABELS.items():
            self.assertIn(key, SECTIONS)
            self.assertTrue(label.startswith("New "))


class PlainNamesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser("p7admin", "p7admin@example.test", "Example-Pass-1!")

    def test_record_types(self):
        kind = ContentType.objects.get_for_model
        self.assertEqual(record_type(kind(KBArticle)), "Knowledge article")
        self.assertEqual(record_type(kind(SLAPolicy)), "SLA policy")
        self.assertEqual(record_type(kind(Ticket)), "Ticket")
        self.assertEqual(record_type(None), "")
        self.assertEqual(record_type(ContentType(app_label="gone", model="oldthing")), "oldthing")  # model removed later

    def test_record_types_of_our_apps_are_distinct(self):
        labels = [record_type(ct) for ct in ContentType.objects.all() if ct.model_class() and ct.model_class().__module__.startswith("apps.")]
        self.assertEqual(sorted(labels), sorted(set(labels)))
        self.assertFalse([label for label in labels if label.lower().startswith("kb ")])

    def test_audit_log_page_filter_and_entry(self):
        kind = ContentType.objects.get_for_model(KBArticle)
        log = AuditLog.objects.create(actor=self.admin, actor_username="p7admin", action="create", content_type=kind, object_id="1",
                                      object_repr="Example article")
        self.client.force_login(self.admin)
        page = self.client.get(reverse("audit_logs:log_list"), {"range": "all", "model": kind.pk})
        self.assertContains(page, "Example article")
        self.assertContains(page, f'<option value="{kind.pk}" selected>Knowledge article</option>', html=True)
        entry = self.client.get(reverse("audit_logs:log_detail", args=[log.pk]))
        self.assertContains(entry, "Knowledge article")
        self.assertNotContains(entry, "knowledge_base, kbarticle")

    def test_path_says_what_is_created(self):
        self.client.force_login(self.admin)
        for name, label in (("accounts:department_create", "New department"), ("sla:calendar_create", "New calendar"),
                            ("sla:policy_create", "New policy"), ("tickets:category_create", "New category"),
                            ("tickets:ticket_create", "New ticket"), ("accounts:user_create", "New user")):
            self.assertContains(self.client.get(reverse(name)), f'aria-current="page">{label}</span>', msg_prefix=name)

    def test_sign_in_form_is_unchanged(self):
        html = self.client.get(reverse("accounts:login"), {"next": "/kb/"}).content.decode()
        for part in ('name="username"', 'name="password"', 'name="next" value="/kb/"', 'name="csrfmiddlewaretoken"', "data-password-toggle",
                     "data-theme-toggle", "Forgot your password?", "Every sign-in is recorded."):
            self.assertIn(part, html)
        html = self.client.post(reverse("accounts:login"), {"username": "p7admin", "password": "wrong"}).content.decode()
        self.assertIn('class="alert alert-danger', html)
        self.assertIn("Invalid username or password.", html)
