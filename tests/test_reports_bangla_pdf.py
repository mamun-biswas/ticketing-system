"""Bangla text in report exports (Dec 2026).

Cause: the PDF export used reportlab's built-in Helvetica, which has no Bangla letters, so Bangla category names,
titles, departments etc. printed as empty boxes. Fix: text that contains Bangla is set in the bundled Hind Siliguri
font (apps/reports/fonts, SIL OFL) and shaped by HarfBuzz (uharfbuzz) so joined letters and vowel signs are correct;
English-only text keeps Helvetica. Excel files always kept the text (Unicode); this is checked too.
"""
import io
import re
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.reports import exporters
from apps.reports.services import Column, ReportResult, Section
from apps.tickets import services as ts
from apps.tickets.models import Category

User = get_user_model()
BASE = Path(settings.BASE_DIR)
TITLE = "প্রিন্টার কাজ করছে না (জরুরি)"


def result(rows, title="Ticket report", filters=()):
    return ReportResult(key="tickets", title=title, filters=list(filters),
                        sections=[Section(title="Tickets", columns=[Column("Ticket"), Column("Title"), Column("Count", "int")],
                                          rows=rows, totals=["Total", "মোট", 1])])


class BanglaPdfTests(SimpleTestCase):
    def test_detect_bangla(self):
        self.assertTrue(exporters.has_bangla("Mixed: সংযোগ"))
        self.assertFalse(exporters.has_bangla("Plain English - 123"))
        self.assertFalse(exporters.has_bangla(None))

    def test_font_and_shaping_available(self):
        self.assertEqual(exporters.bangla_font_status(), (True, True))

    def test_shaping_joins_letters(self):
        from reportlab.pdfbase.ttfonts import shapeStr
        exporters.bangla_font_status()
        word = "প্রিন্টার"  # 9 characters: conjuncts প্র and ন্ট, i-kar drawn before the consonant
        shaped = shapeStr(word, exporters.BANGLA_FONT, 10)
        self.assertEqual(len(shaped.__shapeData__), 5)

    def test_pdf_embeds_bangla_font_only_when_needed(self):
        r = result([["TKT-2026-000001", TITLE, 1]], filters=["Category: নেটওয়ার্ক"])
        r.sections[0].columns[1] = Column("শিরোনাম")  # Bangla in the (bold) table header
        bn = exporters.to_pdf(r)
        self.assertTrue(bn.startswith(b"%PDF"))
        self.assertTrue(b"HindSiliguri-Regular" in bn)
        self.assertTrue(b"HindSiliguri-Bold" in bn)
        self.assertTrue(b"FontFile2" in bn)  # embedded, so the PDF shows Bangla on any computer
        en = exporters.to_pdf(ReportResult(key="tickets", title="Ticket report", sections=[
            Section(title="Tickets", columns=[Column("Ticket")], rows=[["TKT-2026-000002"]])]))
        self.assertFalse(b"HindSiliguri" in en)

    def test_bangla_title_and_footer(self):
        pdf = exporters.to_pdf(result([["TKT-2026-000001", "English", 1]], title="মাসিক প্রতিবেদন"))
        self.assertTrue(b"HindSiliguri" in pdf)

    def test_missing_font_falls_back_without_error(self):
        with mock.patch.object(exporters, "_bangla_ready", False):
            pdf = exporters.to_pdf(result([["TKT-2026-000001", TITLE, 1]]))
            self.assertEqual(exporters.bangla_font_status(), (False, False))
        self.assertTrue(pdf.startswith(b"%PDF"))

    def test_font_files_licence_and_dependency(self):
        for name in ("HindSiliguri-Regular.ttf", "HindSiliguri-Bold.ttf", "OFL.txt"):
            self.assertTrue((BASE / "apps" / "reports" / "fonts" / name).is_file(), name)
        self.assertIn("SIL OPEN FONT LICENSE", (BASE / "apps" / "reports" / "fonts" / "OFL.txt").read_text(encoding="utf-8").upper())
        self.assertRegex((BASE / "requirements.txt").read_text(encoding="utf-8"), r"(?m)^uharfbuzz>=")
        self.assertRegex((BASE / "requirements.lock").read_text(encoding="utf-8"), r"(?m)^uharfbuzz==")


class BanglaExportViewTests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("ada", email="ada@example.test", password="Str0ng-Test-Pass!")
        self.admin.groups.add(Group.objects.get(name="System Administrator"))
        cat = Category.objects.create(name="নেটওয়ার্ক সমস্যা")
        ts.create_ticket(actor=self.admin, requester=self.admin, title=TITLE, description="বিবরণ", category=cat)
        self.client.force_login(self.admin)

    def test_pdf_export_of_real_report(self):
        r = self.client.get(reverse("reports:detail", args=["tickets"]), {"export": "pdf"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/pdf")
        self.assertTrue(b"HindSiliguri" in r.content)

    def test_excel_export_keeps_bangla(self):
        from openpyxl import load_workbook
        r = self.client.get(reverse("reports:detail", args=["tickets"]), {"export": "xlsx"})
        self.assertEqual(r.status_code, 200)
        wb = load_workbook(io.BytesIO(r.content))
        values = {str(c.value) for ws in wb.worksheets for row in ws.iter_rows() for c in row if c.value}
        self.assertTrue(any("নেটওয়ার্ক সমস্যা" in v or TITLE in v for v in values))

    def test_web_page_shows_bangla(self):
        r = self.client.get(reverse("reports:detail", args=["tickets"]))
        self.assertContains(r, "নেটওয়ার্ক সমস্যা")

    def test_system_status_check(self):
        from apps.operations.services import configuration_checks
        check = next(c for c in configuration_checks() if c.title == "Bangla text in PDF reports")
        self.assertEqual((check.area, check.state), ("Reports", "ok"))
        with mock.patch.object(exporters, "_bangla_ready", True), \
                mock.patch("reportlab.pdfbase.ttfonts.TTFont.shapable", new_callable=mock.PropertyMock, return_value=False):
            check = next(c for c in configuration_checks() if c.title == "Bangla text in PDF reports")
        self.assertEqual(check.state, "fail")
        self.assertIn("uharfbuzz", check.detail)
        self.assertTrue(re.search(r"pip install -r requirements\.txt", check.detail))
