"""Ticket report: status filter; PDF and Excel exports: professional layout (owner request 22 Dec 2026).

See docs/phases/POST_PHASE_10_CHANGES.md sections 59 and 60 (second Excel layout). The look itself was checked on rendered pages; these tests keep the
rules behind it: what is filtered, what is printed, page numbers, print set-up, column widths and speed.
"""
import io
import re
import zipfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from openpyxl import load_workbook

from apps.audit_logs.models import AuditAction, AuditLog
from apps.reports import exporters, services
from apps.reports.forms import ReportFilterForm
from apps.reports.services import Column, ReportFilters, ReportResult, Section
from apps.tickets import services as ticket_services
from apps.tickets.models import Ticket

from .test_phase9 import P, S, World, detail_pairs


def pdf_text(result):
    """The PDF with uncompressed pages, so the drawn text can be searched."""
    with mock.patch("reportlab.rl_config.pageCompression", 0):
        return exporters.to_pdf(result).decode("latin-1")


def table(rows, columns=None, **kw):
    result = ReportResult("example", "Example report", filters=["Created: 01 Dec 2026 - 22 Dec 2026"], **kw)
    result.sections.append(Section("Rows", columns or [Column("Name"), Column("Count", "int")], rows))
    return result


class StatusWorld(World):
    """One ticket in each status (set directly: only the reports are tested here)."""

    def setUp(self):
        super().setUp()
        self.by_status = {}
        for value, label in S.choices:
            t = self.ticket(title=f"Ticket {label}")
            Ticket.objects.filter(pk=t.pk).update(status=value)
            self.by_status[value] = Ticket.objects.get(pk=t.pk)

    def numbers(self, status, user=None, **kw):
        result = services.ticket_report(user or self.tm, self.filters(status=status, **kw))
        return {row[0][0] for row in self.section(result, "tickets").rows}

    def expected(self, *values):
        return {self.by_status[v].number for v in values}


# ===================================================================== status filter
class StatusFilterTests(StatusWorld):
    def test_each_status_lists_only_its_tickets(self):
        for value, _ in S.choices:
            self.assertEqual(self.numbers(value), self.expected(value), value)

    def test_no_status_lists_everything_as_before(self):
        result = services.ticket_report(self.tm, self.filters())
        self.assertEqual(self.numbers(""), self.expected(*S.values))
        self.assertEqual(result.title, "Ticket report")
        self.assertEqual([r[0] for r in self.section(result, "status").rows], [label for _, label in S.choices])
        self.assertEqual(result.chart["type"], "doughnut")
        self.assertFalse(any(line.startswith("Status") for line in result.filters))

    def test_not_resolved_closed_is_the_ticket_list_group(self):
        self.assertEqual(self.numbers("active"), self.expected(*ticket_services.ACTIVE_STATUSES))

    def test_figures_and_tables_follow_the_filter(self):
        result = services.ticket_report(self.tm, self.filters(status=S.PENDING))
        self.assertEqual(result.title, "Ticket report - Pending")
        self.assertIn("Status: Pending", result.filters)
        self.assertEqual((self.summary(result)["Tickets"], self.summary(result)["Unresolved"]), (1, 1))
        self.assertEqual(self.section(result, "status").rows, [["Pending", 1, 100]])
        self.assertEqual(self.section(result, "status").totals, ["Total", 1, 100])
        self.assertEqual(sum(r[1] for r in self.section(result, "priority").rows), 1)
        self.assertEqual((result.chart["type"], result.chart["title"]), ("bar", "Tickets by priority"))
        active = services.ticket_report(self.tm, self.filters(status="active"))
        self.assertEqual(len(self.section(active, "status").rows), 5)
        self.assertEqual(active.title, "Ticket report - Not resolved/closed")

    def test_combines_with_the_other_filters(self):
        high = self.ticket(title="High pending", priority=P.HIGH)
        Ticket.objects.filter(pk=high.pk).update(status=S.PENDING)
        self.assertEqual(self.numbers(S.PENDING, priority=P.HIGH), {high.number})
        old = self.by_status[S.PENDING]
        Ticket.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=90))
        self.assertEqual(self.numbers(S.PENDING), {high.number})  # the period (created) still applies

    def test_visibility_is_kept(self):
        self.assertEqual(self.numbers(S.PENDING, user=self.req2), set())

    def test_form(self):
        form = ReportFilterForm({}, user=self.tm, fields=services.REPORTS["tickets"].filters)
        self.assertEqual(form.fields["status"].choices[0], ("", "All statuses"))
        self.assertEqual({v for v, _ in form.fields["status"].choices}, {"", "active", *S.values})
        self.assertFalse(ReportFilterForm({"status": "nonsense"}, user=self.tm, fields=services.REPORTS["tickets"].filters).is_valid())
        for key, report in services.REPORTS.items():
            fields = ReportFilterForm({}, user=self.tm, fields=report.filters).fields
            self.assertEqual("status" in fields, key == "tickets", key)

    def test_page_and_exports(self):
        self.login("tm")
        page = self.get("tickets", status=S.IN_PROGRESS)
        self.assertContains(page, "Ticket report - In progress")
        self.assertContains(page, '<option value="in_progress" selected>In progress</option>', html=True)
        self.assertContains(page, "Ticket In progress")
        self.assertNotContains(page, "Ticket Pending")
        self.assertIn("status=in_progress", page.context["export_base"])

        r = self.get("tickets", status=S.IN_PROGRESS, export="xlsx")
        self.assertRegex(r["Content-Disposition"], r'filename="ticket_report_in_progress_\d{8}_\d{4}\.xlsx"')
        sheet = load_workbook(io.BytesIO(r.content))["Tickets"]
        self.assertEqual([c.value for c in sheet["B"] if c.value], ["Title", "Ticket In progress"])
        r = self.get("tickets", status=S.IN_PROGRESS, export="pdf")
        self.assertTrue(r.content.startswith(b"%PDF"))
        self.assertRegex(r["Content-Disposition"], r'filename="ticket_report_in_progress_\d{8}_\d{4}\.pdf"')
        for entry in AuditLog.objects.filter(action=AuditAction.EXPORT):
            self.assertIn("Status: In progress", entry.changes["filters"][1])

    def test_buttons_stay_beside_the_title(self):
        """A long description wraps next to *Other reports* / *Export* instead of pushing them down (section 61; the
        positions were measured in a browser)."""
        self.login("tm")
        self.assertContains(self.get("tickets"), 'class="tv-page-header"')
        css = (Path(settings.BASE_DIR) / "static" / "css" / "app.css").read_text(encoding="utf-8")
        self.assertRegex(css, r"@media \(min-width: 768px\) \{\s*\.tv-page-header \{ flex-wrap: nowrap; \}")  # every page since section 62
        self.assertIn(".tv-page-header > .tv-page-actions { flex: none; max-width: 60%;", css)

    def test_invalid_status(self):
        self.login("tm")
        self.assertIsNone(self.get("tickets", status="nonsense").context["result"])
        self.assertEqual(self.get("tickets", status="nonsense", export="pdf").status_code, 404)

    def test_status_without_tickets_still_exports(self):
        Ticket.objects.filter(status=S.REJECTED).update(status=S.NEW)
        self.login("tm")
        self.assertContains(self.get("tickets", status=S.REJECTED), "No data for the selected filters.")
        for fmt in ("pdf", "xlsx"):
            self.assertEqual(self.get("tickets", status=S.REJECTED, export=fmt).status_code, 200, fmt)

    def test_exports_name_who_generated_them(self):
        self.tm.first_name, self.tm.last_name = "Mina", "Manager"
        self.tm.save()
        self.login("tm")
        wb = load_workbook(io.BytesIO(self.get("tickets", export="xlsx").content))
        self.assertIn(("Generated by", "Mina Manager"), detail_pairs(wb))


# ===================================================================== PDF
class PdfLayoutTests(SimpleTestCase):
    def test_page_x_of_y_and_running_header(self):
        text = pdf_text(table([[f"Row {i}", i] for i in range(120)]))
        pages = int(re.search(r"/Count (\d+)", text)[1])  # as the PDF file itself says
        self.assertGreater(pages, 2)
        self.assertEqual(re.findall(r"\((Page \d+ of \d+)\)", text), [f"Page {n} of {pages}" for n in range(1, pages + 1)])
        # the organisation: once in the letterhead, then in the running header of every later page (drawn text only)
        self.assertEqual(text.count("(Titas Gas Transmission and Distribution PLC) Tj"), pages)

    def test_details_block(self):
        result = table([["A", 1]], generated_by="Mina Manager")
        text = pdf_text(result)
        for part in ("Tickets created", "01 Dec 2026 - 22 Dec 2026", "Generated on", "Generated by", "Mina Manager"):
            self.assertIn(f"({part})", text, part)
        self.assertEqual(exporters.detail_rows(ReportResult("x", "X", filters=["Year 2026"]))[0], ("Period", "Year 2026"))
        self.assertEqual(exporters.detail_rows(ReportResult("x", "X", filters=[services.ALL_TICKETS]))[0][0], "Scope")
        self.assertNotIn("Generated by", [label for label, _ in exporters.detail_rows(ReportResult("x", "X"))])

    def test_column_widths(self):
        from reportlab.pdfbase.pdfmetrics import stringWidth

        def measure(text, bold=False):
            return stringWidth(text, "Helvetica-Bold" if bold else "Helvetica", 7.5)
        cols = [Column("Ticket", "link"), Column("Title"), Column("Status"), Column("Created", "datetime"), Column("Resolution time", "hours")]
        rows = [[("TKT-2026-000001", 1), "The printer on the second floor does not print " * 4, "In progress", timezone.now(), 1234.5]]
        for usable in (300, 500, 770):
            widths = exporters.column_widths(cols, rows, usable, measure)
            self.assertAlmostEqual(sum(widths), usable, places=3)
        self.assertGreaterEqual(widths[0], measure("TKT-2026-000001") + 2 * exporters.CELL_PADDING)  # numbers never break
        self.assertGreaterEqual(widths[4], measure("Resolution", True) + 2 * exporters.CELL_PADDING)  # nor heading words
        self.assertEqual(max(widths), widths[1])

    def test_numbers_are_right_aligned(self):
        from reportlab import platypus
        styles = []
        real = platypus.TableStyle
        with mock.patch.object(platypus, "TableStyle", side_effect=lambda cmds: styles.append(cmds) or real(cmds)):
            exporters.to_pdf(table([["A", 1]]))
        self.assertTrue(any(("ALIGN", (1, 1), (1, -1), "RIGHT") in s for s in styles))
        self.assertFalse(any(("ALIGN", (0, 1), (0, -1), "RIGHT") in s for s in styles))

    def test_awkward_content(self):
        empty = ReportResult("e", "Empty")
        self.assertTrue(exporters.to_pdf(empty).startswith(b"%PDF"))
        for rows in ([], [["x" * 300, 1]], [["bad\x0bcharacter & <tag>", None]], [["", None]]):
            self.assertTrue(exporters.to_pdf(table(rows)).startswith(b"%PDF"))
            self.assertTrue(exporters.to_xlsx(table(rows)).startswith(b"PK"))
        wide = table([["text"] * 30], columns=[Column(f"Heading number {i}") for i in range(30)])
        self.assertTrue(exporters.to_pdf(wide).startswith(b"%PDF"))

    def test_works_without_the_logo_file(self):
        with mock.patch.object(exporters, "LOGO", exporters.FONT_DIR / "missing.png"):
            self.assertTrue(exporters.to_pdf(table([["A", 1]])).startswith(b"%PDF"))
            self.assertTrue(exporters.to_xlsx(table([["A", 1]])).startswith(b"PK"))


# ===================================================================== Excel
class ExcelLayoutTests(SimpleTestCase):
    def book(self, result):
        return load_workbook(io.BytesIO(exporters.to_xlsx(result)))

    def chart(self, result):
        """The XML of the chart in the file (openpyxl does not read charts back completely)."""
        with zipfile.ZipFile(io.BytesIO(exporters.to_xlsx(result))) as z:
            names = [n for n in z.namelist() if n.startswith("xl/charts/chart")]
            return z.read(names[0]).decode() if names else ""

    def with_chart(self, **spec):
        result = table([["Alpha", 3], ["Beta", 0]], summary=[("Tickets", 3, "int"), ("Avg. time", None, "hours")])
        result.chart = {"type": "bar", "title": "Per name", "labels": ["Alpha", "Beta"],
                        "datasets": [{"label": "Count", "data": [3, 0]}], **spec}
        return result

    def test_print_setup(self):
        wb = self.book(table([["A", 1], ["B", 2]]))
        for sheet in wb.worksheets:
            self.assertEqual((sheet.page_setup.orientation, str(sheet.page_setup.paperSize)), ("landscape", "9"))  # 9 = A4
            self.assertTrue(sheet.sheet_properties.pageSetUpPr.fitToPage)
            self.assertEqual(sheet.page_setup.fitToWidth, 1)
            self.assertEqual(sheet.oddFooter.right.text, "Page &P of &N")
        self.assertEqual(wb["Summary"].page_setup.fitToHeight, 1)  # always one page
        sheet = wb["Rows"]
        self.assertEqual(sheet.page_setup.fitToHeight, 0)
        self.assertEqual(sheet.print_title_rows, "$1:$5")
        self.assertEqual((sheet.freeze_panes, sheet.print_area), ("A6", "'Rows'!$A$1:$B$7"))

    @override_settings(APP_NAME="Gas & Power")
    def test_ampersand_in_print_footer(self):
        self.assertEqual(self.book(table([["A", 1]]))["Rows"].oddFooter.left.text, "Gas && Power | Example report")

    def test_every_table_sheet_has_its_own_title(self):
        sheet = self.book(table([["A", 1]]))["Rows"]
        self.assertEqual([sheet[f"A{n}"].value for n in (1, 2)],
                         ["Titas Gas Transmission and Distribution PLC", "Example report: Rows"])
        self.assertTrue(sheet["A3"].value.startswith("Created: 01 Dec 2026 - 22 Dec 2026; Generated "))
        self.assertEqual([c.value for c in sheet[5]], ["Name", "Count"])

    def test_filter_buttons_only_on_long_tables_without_the_total(self):
        self.assertIsNone(self.book(table([["A", 1]]))["Rows"].auto_filter.ref)
        result = table([[f"R{i}", i] for i in range(20)])
        result.sections[0].totals = ["Total", 190]
        sheet = self.book(result)["Rows"]
        self.assertEqual(sheet.auto_filter.ref, "A5:B25")
        self.assertEqual([c.value for c in sheet[26]], ["Total", 190])
        self.assertTrue(sheet["A26"].font.bold)

    def test_values_stay_numbers_and_dates(self):
        when = timezone.now()
        cols = [Column("N", "int"), Column("H", "hours"), Column("P", "pct"), Column("D", "datetime")]
        row = self.book(table([[1200, 2.5, 40, when]], columns=cols))["Rows"][6]
        self.assertEqual([c.value for c in row[:3]], [1200, 2.5, 40])
        self.assertEqual(row[3].value.replace(microsecond=0), timezone.localtime(when).replace(tzinfo=None, microsecond=0))
        self.assertEqual([c.number_format for c in row], ["#,##0", '#,##0.0" h"', '0"%"', "dd mmm yyyy hh:mm"])
        self.assertEqual(row[0].alignment.horizontal, "right")

    def test_links_and_control_characters(self):
        wb = self.book(table([["bad\x0bname", 1]]))
        self.assertEqual(wb["Rows"]["A6"].value, "badname")
        for sheet, target in ((wb["Summary"], "'Rows'!A1"), (wb["Rows"], "'Summary'!A1")):
            self.assertEqual([c.hyperlink.location for c in sheet["A"] if c.hyperlink], [target])

    def test_formula_text_stays_text(self):
        result = self.with_chart(labels=["=1+1", "Beta"])
        result.sections[0].rows[0][0] = "=1+1"
        result.generated_by = "=cmd()"
        wb = self.book(result)
        self.assertEqual(wb["Rows"]["A6"].value, "'=1+1")
        values = [v for sheet in wb.worksheets for row in sheet.iter_rows(values_only=True) for v in row if isinstance(v, str)]
        self.assertIn("'=cmd()", values)
        self.assertFalse([v for v in values if v.startswith("=")])

    def test_key_figures(self):
        pairs = {c.value: c for row in self.book(self.with_chart())["Summary"].iter_rows() for c in row if c.value is not None}
        self.assertEqual(pairs["Tickets"].offset(row=1).value, 3)
        self.assertEqual(pairs["Avg. time"].offset(row=1).value, "—")
        for count in range(1, 7):
            self.assertEqual(sum(exporters._tile_spans(count)), exporters.GRID, count)

    def test_summary_chart(self):
        xml = self.chart(self.with_chart())
        self.assertIn('<barDir val="bar"', xml)
        self.assertEqual(xml.count("<ser>"), 1)
        sheet = self.book(self.with_chart())["Summary"]
        first = next(c.row for c in sheet["A"] if c.value == "Alpha")
        self.assertEqual((sheet.cell(first, 4).value, sheet.cell(first + 1, 4).value), (3, 0))
        self.assertIn(f"$A${first}:$A${first + 1}", xml)  # names and figures come from the table beside the chart
        self.assertIn(f"$D${first}:$D${first + 1}", xml)
        two = [{"label": "Done", "data": [1, 2]}, {"label": "Open", "data": [3, None]}]
        self.assertIn('<grouping val="stacked"', self.chart(self.with_chart(datasets=two, stacked=True)))
        months = self.with_chart(datasets=two)
        months.key = "periods-monthly"
        self.assertIn('<barDir val="col"', self.chart(months))
        self.assertEqual(self.chart(table([["A", 1]])), "")  # a report without a chart

    def test_marked_words(self):
        cols = [Column("Ticket"), Column("Priority"), Column("Status"), Column("SLA")]
        sheet = self.book(table([["T", "Critical", "Pending", "Breached"]], columns=cols))["Rows"]
        rules = {(str(area.sqref), rule.formula[0]) for area in sheet.conditional_formatting for rule in area.rules}
        for expected in (("B6", '"Critical"'), ("C6", '"Pending"'), ("D6", '"Breached"')):
            self.assertIn(expected, rules)
        # the words follow the labels of the application
        self.assertEqual(set(exporters.MARKS["Status"]), {label for _, label in S.choices})
        self.assertLessEqual(set(exporters.MARKS["Priority"]), {label for _, label in P.choices})

    def test_widths_and_row_heights(self):
        cols = [Column(f"Text {i}") for i in range(12)]
        widths = exporters._sheet_widths(cols, [["a rather long piece of text that would need room"] * 12])
        self.assertEqual(sorted(set(widths)), [16, 32])  # wide table: text wraps instead of printing tiny
        self.assertEqual(exporters._sheet_widths([Column("Name")], [["x" * 100]]), [exporters.XLSX_MIN_TABLE])
        long = self.book(table([["word " * 60, 1], ["short", 2]]))["Rows"]
        self.assertGreater(long.row_dimensions[6].height, 2 * long.row_dimensions[7].height)
        huge = self.book(table([["word " * 5000, 1]]))["Rows"]
        self.assertLessEqual(huge.row_dimensions[6].height, 409)  # more makes Excel report a damaged file

    def test_every_report_shape(self):
        """No figures, many figures, long filter values, no sections, no chart: the file is still written."""
        self.assertTrue(exporters.to_xlsx(ReportResult("e", "Empty")).startswith(b"PK"))
        many = self.with_chart()
        many.summary = [(f"Figure {i}", i, "int") for i in range(9)]
        many.filters = ["Category: " + "a long category name " * 12, "Priority: High", "Vendor: Acme"]
        self.assertEqual(self.book(many).sheetnames, ["Summary", "Rows"])

    def test_work_per_row_does_not_grow(self):
        """`max_row` scans the whole sheet: asking for it per row made 6,000 rows take 55 s during development."""
        from openpyxl.worksheet.worksheet import Worksheet
        calls = []
        real = Worksheet.max_row.fget
        with mock.patch.object(Worksheet, "max_row", property(lambda sheet: calls.append(1) or real(sheet))):
            exporters.to_xlsx(table([["A", 1]] * 5))
            few = len(calls)
            calls.clear()
            exporters.to_xlsx(table([["A", 1]] * 300))
        self.assertEqual(len(calls), few)


class PeriodDefaultsTests(StatusWorld):
    def test_filters_object_defaults_to_every_status(self):
        self.assertEqual(ReportFilters().status, "")
        self.assertEqual(ReportFilters.from_cleaned({"status": "pending"}).status, "pending")
        self.assertEqual(services.status_values(""), tuple(S.values))
