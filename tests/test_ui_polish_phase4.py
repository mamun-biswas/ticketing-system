"""UI polish phase 4 (Dec 2026): forms - one spacing rule, plain labels, required note, calm error summary, approval box.

Look and behaviour were checked in a real browser - see POST_PHASE_10_CHANGES section 65.
"""
import re
from pathlib import Path

from django import forms
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.forms import DepartmentForm, StyledPasswordChangeForm, UserUpdateForm
from apps.accounts.models import Department
from apps.common.forms import BootstrapFormMixin
from apps.dashboard.templatetags.shell_tags import has_required
from apps.sla.forms import PolicyForm
from apps.vendors.forms import VendorContactForm, VendorContractForm
from apps.vendors.models import Vendor

from .test_ui_refinement_phase1 import CSS

TEMPLATES = Path(settings.BASE_DIR) / "templates"


class Sample(BootstrapFormMixin, forms.Form):
    need = forms.ChoiceField(choices=[("", "---------"), ("a", "A")])
    free = forms.ChoiceField(choices=[("", "---------"), ("a", "A")], required=False)
    own = forms.ChoiceField(choices=[("", "Anyone"), ("a", "A")], required=False)
    dept = forms.ModelChoiceField(Department.objects.none(), required=False)
    plain = forms.CharField(label="Is active", required=False)


class OnlyOptional(BootstrapFormMixin, forms.Form):
    note = forms.CharField(required=False)


class PlainWordsTests(SimpleTestCase):
    def test_empty_choices(self):
        f = Sample()
        self.assertEqual(list(f.fields["need"].choices), [("", "— Choose —"), ("a", "A")])
        self.assertEqual(list(f.fields["free"].choices)[0], ("", "— None —"))
        self.assertEqual(list(f.fields["own"].choices)[0], ("", "Anyone"))  # own wording stays
        self.assertEqual(f.fields["dept"].empty_label, "— None —")

    def test_labels(self):
        self.assertEqual(Sample().fields["plain"].label, "Active")

    def test_class_level_fields_are_not_changed(self):
        Sample()
        self.assertEqual(list(Sample.base_fields["need"].choices)[0], ("", "---------"))
        self.assertEqual(Sample.base_fields["plain"].label, "Is active")

    def test_an_empty_required_choice_is_still_refused(self):
        f = Sample({"need": ""})
        self.assertFalse(f.is_valid())
        self.assertIn("need", f.errors)

    def test_model_names_stay(self):
        self.assertEqual(Department._meta.get_field("is_active").verbose_name, "is active")


class RequiredNoteTests(SimpleTestCase):
    def test_filter(self):
        self.assertTrue(has_required(Sample()))
        self.assertFalse(has_required(OnlyOptional()))
        self.assertFalse(has_required(None))

    def test_every_action_bar_with_input_has_the_note(self):
        for path in TEMPLATES.rglob("*.html"):
            text = path.read_text(encoding="utf-8")
            if '<div class="tv-form-actions">' in text and path.name not in ("role_confirm_delete.html", "settings.html"):
                self.assertRegex(text, r'<div class="tv-form-actions">\s*\{% include "components/required_note.html" %\}', path.name)


class FormCssTests(SimpleTestCase):
    def test_spacing_rule(self):
        self.assertIn(".tv-form-section { margin: 0; padding: var(--sp-6) var(--sp-6) var(--sp-1);", CSS)
        self.assertIn(".tv-form-section .mb-3 { margin-bottom: var(--sp-5) !important; }", CSS)

    def test_error_summary_text_is_normal(self):
        rule = re.search(r"\n\.tv-error-summary \{ (--bs-alert-bg[^}]*)\}", CSS).group(1)
        self.assertIn("--bs-alert-color: var(--tv-text);", rule)
        self.assertIn(".tv-error-summary:focus { border-color: transparent; }", CSS)

    def test_approval_box_has_no_thick_edge(self):
        rule = re.search(r"\n\.tv-approval \{([^}]*)\}", CSS).group(1)
        self.assertNotIn("border-left", rule)

    def test_settings_rows(self):
        self.assertIn(".tv-switch-list .form-check { flex-direction: row-reverse;", CSS)


class FormPageTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("p4.admin", password="x-Pass-1234", email="p4@example.test")
        self.client.force_login(self.admin)
        self.vendor = Vendor.objects.create(name="Example Systems")

    def html(self, name, *args):
        return self.client.get(reverse(name, args=args)).content.decode()

    def test_labels_on_real_forms(self):
        self.assertEqual(DepartmentForm().fields["is_active"].label, "Active")
        self.assertEqual(VendorContactForm(vendor=self.vendor).fields["is_primary"].label, "Primary contact")
        self.assertEqual(VendorContractForm(vendor=self.vendor).fields["contract_no"].label, "Contract number")
        self.assertEqual(StyledPasswordChangeForm(self.admin).fields["old_password"].label, "Current password")
        self.assertEqual(list(PolicyForm().fields["priority"].choices)[0], ("", "— Choose —"))
        self.assertEqual(UserUpdateForm(instance=self.admin, actor=self.admin).fields["employee_id"].label, "Employee ID")

    def test_pages_have_no_technical_words(self):
        for name, args in (("accounts:department_create", ()), ("accounts:user_create", ()), ("sla:policy_create", ()), ("sla:calendar_create", ()),
                           ("tickets:category_create", ()), ("vendors:vendor_create", ()), ("vendors:contract_create", (self.vendor.pk,)),
                           ("vendors:contact_create", (self.vendor.pk,)), ("vendors:document_create", (self.vendor.pk,))):
            html = self.html(name, *args)
            for word in ("---------", ">Is active", ">Is confidential", ">Is primary", ">Employee id", ">Contract no<"):
                self.assertNotIn(word, html, name)
            self.assertIn('<p class="tv-form-note" aria-hidden="true">', html, name)

    def test_errors_use_the_new_label(self):
        r = self.client.post(reverse("vendors:contract_create", args=[self.vendor.pk]), {"title": "Example"})
        self.assertContains(r, 'data-error-field="contract_no">Contract number</a>: This field is required.')

    def test_note_missing_without_required_fields(self):
        self.assertNotIn("tv-form-note", self.html("notifications:settings"))

    def test_requester_label_only_for_screen_readers(self):
        self.assertRegex(self.html("tickets:ticket_create"), r'<label class="form-label visually-hidden" for="id_requester">Requester')
