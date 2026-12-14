"""Sub-category filter on the ticket list and the reports (owner request, Dec 2026).

The sub-category dropdown lists every sub-category (option `data-parent` = parent id); `static/js/app.js` narrows it
to the chosen parent category. The server filters by sub-category alone or together with its category and refuses a
sub-category that does not belong to the chosen category.
"""
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from django.urls import reverse

from apps.audit_logs.models import AuditAction, AuditLog
from apps.reports import services as reports
from apps.reports.forms import ReportFilterForm
from apps.tickets import services
from apps.tickets.forms import TicketFilterForm
from apps.tickets.models import Category

User = get_user_model()
PW = "Str0ng-Test-Pass!"


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


class SubcategoryFilterBase(TestCase):
    def setUp(self):
        self.admin = make_user("admin", "System Administrator")
        self.hw = Category.objects.create(name="Test Hardware")
        self.sw = Category.objects.create(name="Test Software")
        self.printer = Category.objects.create(name="Printer", parent=self.hw)
        self.laptop = Category.objects.create(name="Laptop", parent=self.hw)
        self.erp = Category.objects.create(name="ERP", parent=self.sw)
        self.t_printer = self.ticket("Printer jam", self.hw, self.printer)
        self.t_laptop = self.ticket("Laptop slow", self.hw, self.laptop)
        self.t_hw = self.ticket("Hardware general", self.hw)
        self.t_erp = self.ticket("ERP login", self.sw, self.erp)
        self.client.login(username="admin", password=PW)

    def ticket(self, title, category, subcategory=None):
        return services.create_ticket(actor=self.admin, requester=self.admin, title=title, description="Details",
                                      category=category, subcategory=subcategory)


class TicketListFilterTests(SubcategoryFilterBase):
    def titles(self, **params):
        response = self.client.get(reverse("tickets:ticket_list"), params)
        self.assertEqual(response.status_code, 200)
        return {t.title for t in response.context["tickets"]}, response

    def test_filter_by_subcategory_alone(self):
        titles, _ = self.titles(subcategory=self.printer.pk)
        self.assertEqual(titles, {"Printer jam"})

    def test_filter_by_category_and_subcategory(self):
        titles, _ = self.titles(category=self.hw.pk, subcategory=self.laptop.pk)
        self.assertEqual(titles, {"Laptop slow"})
        titles, _ = self.titles(category=self.hw.pk)
        self.assertEqual(titles, {"Printer jam", "Laptop slow", "Hardware general"})

    def test_mismatched_pair_is_refused(self):
        form = TicketFilterForm({"category": self.sw.pk, "subcategory": self.printer.pk}, user=self.admin)
        self.assertFalse(form.is_valid())
        self.assertIn("not a subcategory", str(form.errors["subcategory"]))  # one spelling (Dec 2026, audit L7)

    def test_parent_category_is_not_a_subcategory_choice(self):
        form = TicketFilterForm({"subcategory": self.hw.pk}, user=self.admin)
        self.assertFalse(form.is_valid())

    def test_chip_and_markup(self):
        _, response = self.titles(category=self.hw.pk, subcategory=self.printer.pk)
        html = response.content.decode()
        self.assertContains(response, "Subcategory")
        self.assertIn("Printer", html)
        self.assertIn("data-category-select", html)
        self.assertIn("data-subcategory-filter", html)
        self.assertRegex(html, rf'value="{self.printer.pk}"[^>]*data-parent="{self.hw.pk}"')
        self.assertIn("All subcategories", html)
        chips = " ".join(str(c) for c in response.context["filter_chips"])
        self.assertIn("Test Hardware › Printer", chips)

    def test_unfiltered_list_unchanged(self):
        titles, _ = self.titles()
        self.assertEqual(titles, {"Printer jam", "Laptop slow", "Hardware general", "ERP login"})


class ReportFilterTests(SubcategoryFilterBase):
    def test_form_has_subcategory_with_category(self):
        form = ReportFilterForm({}, user=self.admin, fields=reports.REPORTS["tickets"].filters)
        self.assertIn("subcategory", form.fields)
        form = ReportFilterForm({"category": self.sw.pk, "subcategory": self.printer.pk}, user=self.admin,
                                fields=reports.REPORTS["tickets"].filters)
        self.assertFalse(form.is_valid())

    def test_ticket_report_filters_and_describes(self):
        url = reverse("reports:detail", args=["tickets"])
        response = self.client.get(url, {"subcategory": self.printer.pk})
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("Printer jam", html)
        self.assertNotIn("Laptop slow", html)
        self.assertIn("Subcategory: Test Hardware › Printer", html)

    def test_export_audit_records_subcategory(self):
        url = reverse("reports:detail", args=["tickets"])
        response = self.client.get(url, {"subcategory": self.erp.pk, "export": "xlsx"})
        self.assertEqual(response.status_code, 200)
        entry = AuditLog.objects.filter(action=AuditAction.EXPORT).latest("id")
        self.assertIn("Subcategory: Test Software › ERP", str(entry.changes))


class ScriptTests(TestCase):
    def test_logic_lives_in_app_js(self):
        static = Path(settings.BASE_DIR) / "static" / "js"
        self.assertIn("data-subcategory-select", (static / "app.js").read_text(encoding="utf-8"))
        self.assertNotIn("querySelectorAll('#id_subcategory option')",
                         (static / "tickets.js").read_text(encoding="utf-8"))

    def test_ticket_form_still_marks_selects(self):
        make_user("staff", "System Administrator")
        self.client.login(username="staff", password=PW)
        Category.objects.create(name="Parent X")
        response = self.client.get(reverse("tickets:ticket_create"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "data-subcategory-select")
        self.assertContains(response, "data-category-select")
