"""UI/UX Group 3 (Dec 2026): forms - error summary (audit M2), unsaved-changes guard (M1), touch-aware paste hints (L4),
one spelling "Subcategory" (L7).

M2: after a failed save the page opened at the top with errors only next to each field, below the fold on long forms.
`components/form_errors.html` now lists every problem with a link to its field; app.js focuses it (role="alert").
M1: leaving a form lost what was typed. `form[data-unsaved-guard]` (app.js) lets the browser ask first - only when a
field changed and the form was not submitted, or when the page shows a failed save.
The browser behaviour (focus, links, prompts for typed / failed-save / composer, none for unchanged / reverted / saved)
was checked with Playwright on the QA server; see docs/phases/POST_PHASE_10_CHANGES.md section 17.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.dashboard.templatetags.shell_tags import form_error_count
from django import forms

User = get_user_model()
ROOT = Path(settings.BASE_DIR)
PW = "Str0ng-Test-Pass!"
FORM_PAGES = ["components/simple_form_page.html", "incidents/form.html", "vendors/child_form.html",
              "knowledge_base/article_form.html", "knowledge_base/category_form.html", "tickets/ticket_form.html",
              "accounts/profile.html", "accounts/password_change.html", "accounts/role_form.html", "accounts/user_form.html",
              "accounts/user_password_reset.html", "sla/form.html", "accounts/role_confirm_delete.html",
              "notifications/settings.html"]
GUARDED = ["components/simple_form_page.html", "incidents/form.html", "vendors/child_form.html",
           "knowledge_base/article_form.html", "knowledge_base/category_form.html", "tickets/ticket_form.html",
           "accounts/profile.html", "accounts/role_form.html", "accounts/user_form.html", "sla/form.html",
           "notifications/settings.html"]


def tpl(name):
    return (ROOT / "templates" / name).read_text(encoding="utf-8")


def summary(html):
    m = re.search(r'<div class="alert alert-danger tv-error-summary[^"]*" role="alert" tabindex="-1" data-error-summary>(.*?)</ul>',
                  html, re.S)
    return m.group(1) if m else None


class ErrorSummaryTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("adm", email="adm@example.test", password=PW)
        self.admin.groups.add(Group.objects.get(name="System Administrator"))
        self.client.force_login(self.admin)

    def test_failed_save_lists_every_problem_with_links(self):
        html = self.client.post(reverse("tickets:ticket_create"), {"priority": "medium"}).content.decode()
        s = summary(html)
        self.assertIsNotNone(s)
        self.assertIn("Please correct 3 problems before saving.", s)
        self.assertIn('<a href="#id_title" data-error-field="title">Title</a>: This field is required.', s)
        self.assertIn('<a href="#id_description" data-error-field="description">Description</a>', s)
        self.assertLess(html.index("data-error-summary"), html.index('name="title"'))  # above the fields
        self.assertIn('id="id_title_error"', html)  # inline errors stay

    def test_no_summary_before_a_save(self):
        self.assertIsNone(summary(self.client.get(reverse("tickets:ticket_create")).content.decode()))

    def test_singular_and_form_wide_errors(self):
        html = self.client.post(reverse("accounts:password_change"),
                                {"old_password": "wrong", "new_password1": "Hb5&tYqe", "new_password2": "Hb5&tYqe"}).content.decode()
        s = summary(html)
        self.assertIn("Please correct 1 problem before saving.", s)
        self.assertIn("Your old password was entered incorrectly", s)

    def test_checkbox_group_links_to_its_inputs(self):
        html = self.client.post(reverse("accounts:role_create"), {"name": "Example role"}).content.decode()
        s = summary(html)
        self.assertIn('data-error-field="permissions">Permissions</a>: Select at least one permission.', s)

    def test_error_count_filter(self):
        class Example(forms.Form):
            a = forms.CharField()
            b = forms.IntegerField()

            def clean(self):
                raise forms.ValidationError("Form-wide problem.")
        form = Example(data={"b": "x"})
        form.is_valid()
        self.assertEqual(form_error_count(form), 3)  # a required, b not a number, one form-wide error

    def test_every_form_page_uses_the_component(self):
        old_alert = '{% if form.non_field_errors %}<div class="alert alert-danger'
        for name in FORM_PAGES:
            text = tpl(name)
            self.assertIn('{% include "components/form_errors.html" with form=form %}', text, name)
            self.assertNotIn(old_alert, text, name)

    def test_summary_is_focused_and_links_move_focus(self):
        js = (ROOT / "static/js/app.js").read_text(encoding="utf-8")
        self.assertIn('document.querySelector("[data-error-summary]")', js)
        self.assertIn("summary.focus({preventScroll: true})", js)
        self.assertIn('[data-error-summary] a[data-error-field]', js)
        css = (ROOT / "static/css/app.css").read_text(encoding="utf-8")
        self.assertIn(".tv-error-summary { scroll-margin-top: calc(var(--tv-topbar-height)", css)  # not under the top bar


class UnsavedGuardTests(SimpleTestCase):
    def test_guarded_forms(self):
        for name in GUARDED:
            self.assertRegex(tpl(name), r'<form method="post"[^>]*data-unsaved-guard', name)
        self.assertIn('class="tv-composer" id="composer" data-composer data-unsaved-guard>', tpl("tickets/ticket_detail.html"))
        self.assertRegex(tpl("incidents/incident_detail.html"),
                         r"incident_update_add' incident.pk %\}\" class=\"tv-composer\" id=\"composer\" data-unsaved-guard>")

    def test_not_on_password_or_confirmation_pages(self):
        for name in ("accounts/password_change.html", "accounts/user_password_reset.html", "accounts/role_confirm_delete.html",
                     "accounts/login.html"):
            self.assertNotIn("data-unsaved-guard", tpl(name), name)

    def test_script(self):
        js = (ROOT / "static/js/app.js").read_text(encoding="utf-8")
        self.assertIn('window.addEventListener("beforeunload"', js)
        self.assertIn("!g.lastSubmit.defaultPrevented", js)  # a cancelled submit keeps the guard
        self.assertIn('if (key === "csrfmiddlewaretoken") { return; }', js)
        self.assertIn('failedSave: !!form.querySelector("[data-error-summary]', js)


class PasteHintAndWordingTests(SimpleTestCase):
    def test_paste_hints_switch_on_touch_screens(self):
        # the drop zone moved into components/attach_field.html (shared with the article form, Dec 2026)
        detail = tpl("tickets/ticket_detail.html")
        form = tpl("tickets/ticket_form.html") + tpl("components/attach_field.html") + tpl("knowledge_base/article_form.html")
        self.assertIn('{% include "components/attach_field.html" with field=form.file %}', tpl("tickets/ticket_form.html"))
        self.assertIn('<span class="tv-hint-fine"><i class="icon-clipboard-paste"', detail)
        self.assertIn('<span class="tv-hint-touch"><i class="icon-paperclip" aria-hidden="true"></i> Attach photos or files</span>', detail)
        self.assertIn('<span class="tv-hint-touch">photos or documents</span>', form)
        self.assertNotRegex(form + detail, r"Ctrl\+V(?![^<]*</span>)")  # every Ctrl+V hint sits in a fine-pointer span
        css = (ROOT / "static/css/app.css").read_text(encoding="utf-8")
        self.assertIn(".tv-hint-touch { display: none; }", css)
        coarse = css[css.rindex("@media (pointer: coarse) {"):]
        self.assertIn(".tv-hint-fine { display: none; }", coarse)
        self.assertIn(".tv-hint-touch { display: inline; }", coarse)

    def test_one_spelling_subcategory(self):
        visible = []
        for path in list((ROOT / "templates").rglob("*.html")) + [ROOT / "static/js/app.js"]:
            text = path.read_text(encoding="utf-8")
            text = re.sub(r"\{#.*?#\}|\{% comment %\}.*?\{% endcomment %\}|//[^\n]*", "", text, flags=re.S)
            visible += re.findall(r"[Ss]ub-categor\w*", text)
        for py in ("apps/tickets/forms.py", "apps/reports/services.py"):
            code = re.sub(r'""".*?"""|#[^\n]*', "", (ROOT / py).read_text(encoding="utf-8"), flags=re.S)
            visible += re.findall(r"[Ss]ub-categor\w*", code)
        self.assertEqual(visible, [])


class TemplateCommentTests(SimpleTestCase):
    def test_no_multi_line_hash_comments(self):
        """Django's {# #} comment must fit on one line; a multi-line one is live template code (in Dec 2026 a usage
        example inside one made the error summary include itself)."""
        bad = []
        for path in (ROOT / "templates").rglob("*.html"):
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if line.count("{#") > line.count("#}"):
                    bad.append(f"{path.relative_to(ROOT)}:{n}")
        self.assertEqual(bad, [])
