"""Excel (openpyxl) and PDF (reportlab) output for a `ReportResult`.

Security: text cells that a spreadsheet could treat as a formula (starting with = + - @ tab or CR)
are prefixed with an apostrophe (CSV/formula injection). PDF text is XML-escaped before it is
handed to reportlab's paragraph markup.

Bangla (Dec 2026): reportlab's built-in Helvetica has no Bangla letters (they printed as empty boxes).
Any PDF text that contains Bangla is set in the bundled Hind Siliguri font (apps/reports/fonts, SIL Open
Font License; it also has Latin letters, so mixed text stays in one font), and uharfbuzz shapes it so
conjuncts and vowel signs are drawn correctly. Text without Bangla keeps Helvetica.
"""
from __future__ import annotations

import io
import re
from pathlib import Path
from datetime import datetime
from xml.sax.saxutils import escape

from django.conf import settings
from django.utils import timezone

from .services import PDF_MAX_ROWS

FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
BANGLA_RE = re.compile(r"[\u0980-\u09FF]")
FONT_DIR = Path(__file__).resolve().parent / "fonts"
BANGLA_FONT, BANGLA_FONT_BOLD = "HindSiliguri", "HindSiliguri-Bold"
_bangla_ready = None


def has_bangla(text):
    return bool(BANGLA_RE.search(str(text or "")))


def bangla_font_status():
    """(fonts registered, shaping available) - used by the PDF export and the System status page."""
    global _bangla_ready
    if _bangla_ready is None:
        try:
            from reportlab.lib.fonts import addMapping
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont
            pdfmetrics.registerFont(TTFont(BANGLA_FONT, str(FONT_DIR / "HindSiliguri-Regular.ttf")))
            pdfmetrics.registerFont(TTFont(BANGLA_FONT_BOLD, str(FONT_DIR / "HindSiliguri-Bold.ttf")))
            for bold, italic, name in ((0, 0, BANGLA_FONT), (1, 0, BANGLA_FONT_BOLD), (0, 1, BANGLA_FONT), (1, 1, BANGLA_FONT_BOLD)):
                addMapping(BANGLA_FONT, bold, italic, name)  # <b> inside Bangla text -> the bold file
            _bangla_ready = True
        except Exception:  # missing or unreadable font file: fall back to Helvetica (boxes), never break the export
            _bangla_ready = False
    if not _bangla_ready:
        return False, False
    from reportlab.pdfbase import pdfmetrics
    return True, bool(pdfmetrics.getFont(BANGLA_FONT).shapable)


def safe_text(value):
    text = str(value)
    return "'" + text if text.startswith(FORMULA_PREFIXES) else text


def plain(value, kind):
    """Value for an export cell: numbers stay numbers, dates become local naive datetimes."""
    if value is None or value == "":
        return None
    if kind == "link":
        return safe_text(value[0])
    if kind == "datetime":
        return timezone.localtime(value).replace(tzinfo=None) if isinstance(value, datetime) else value
    if kind in ("int", "hours", "pct"):
        return value if isinstance(value, (int, float)) else safe_text(value)
    return safe_text(value)


def display(value, kind):
    """Text shown on the web page and in the PDF."""
    if value is None or value == "":
        return "—" if kind in ("hours", "pct", "datetime") else ""
    if kind == "link":
        return str(value[0])
    if kind == "hours":
        return f"{value:.1f} h"
    if kind == "pct":
        return f"{value}%"
    if kind == "datetime":
        return timezone.localtime(value).strftime("%d %b %Y %H:%M") if isinstance(value, datetime) else str(value)
    if kind == "int":
        return f"{value:,}" if isinstance(value, int) else str(value)
    return str(value)


def filename(result, ext):
    stamp = timezone.localtime(result.generated_at).strftime("%Y%m%d_%H%M")
    slug = re.sub(r"[^a-z0-9]+", "_", result.title.lower()).strip("_")
    return f"{slug}_{stamp}.{ext}"


# ------------------------------------------------------------------ Excel
NUMBER_FORMATS = {"hours": "0.0", "pct": '0"%"', "datetime": "yyyy-mm-dd hh:mm", "int": "#,##0"}


def _sheet_title(title, used):
    base = re.sub(r"[\[\]:*?/\\]", " ", title)[:28].strip() or "Sheet"
    name, n = base, 2
    while name.lower() in used:
        name, n = f"{base[:25]} {n}", n + 1
    used.add(name.lower())
    return name


def to_xlsx(result) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    head_font, head_fill = Font(bold=True, color="FFFFFF"), PatternFill("solid", fgColor="4F46E5")
    bold = Font(bold=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "Summary"
    used = {"summary"}
    ws.append([safe_text(settings.APP_NAME)])
    ws["A1"].font = Font(bold=True, size=11, color="64748B")
    ws.append([safe_text(result.title)])
    ws["A2"].font = Font(bold=True, size=14)
    ws.append([f"Generated {timezone.localtime(result.generated_at):%d %b %Y %H:%M}"])
    for line in result.filters:
        ws.append([safe_text(line)])
    ws.append([])
    for label, value, kind in result.summary:
        ws.append([safe_text(label), plain(value, kind)])
        cell = ws.cell(row=ws.max_row, column=2)
        if kind in NUMBER_FORMATS:
            cell.number_format = NUMBER_FORMATS[kind]
        ws.cell(row=ws.max_row, column=1).font = bold
    ws.column_dimensions["A"].width = 40
    ws.column_dimensions["B"].width = 18

    for section in result.sections:
        sh = wb.create_sheet(_sheet_title(section.title, used))
        sh.append([safe_text(c.label) for c in section.columns])
        for cell in sh[1]:
            cell.font, cell.fill = head_font, head_fill
            cell.alignment = Alignment(vertical="center")
        rows = section.rows + ([section.totals] if section.totals else [])
        for row in rows:
            sh.append([plain(v, c.kind) for v, c in zip(row, section.columns)])
        for idx, col in enumerate(section.columns, start=1):
            letter = get_column_letter(idx)
            if col.kind in NUMBER_FORMATS:
                for cell in sh[letter][1:]:
                    cell.number_format = NUMBER_FORMATS[col.kind]
            longest = max([len(col.label)] + [len(display(r[idx - 1], col.kind)) for r in rows[:500]])
            sh.column_dimensions[letter].width = min(max(10, longest + 2), 60)
        if section.totals:
            for cell in sh[sh.max_row]:
                cell.font = bold
        if section.note:
            sh.append([])
            sh.append([safe_text(section.note)])
        sh.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


# ------------------------------------------------------------------ PDF
WIDTH_WEIGHT = {"text": 3, "link": 2.2, "datetime": 2.4, "int": 1.3, "hours": 1.5, "pct": 1.3}
CELL_PADDING = 6  # points, left and right (ReportLab's default, now stated explicitly)


def to_pdf(result) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import cm
    from reportlab.platypus import LongTable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    buf = io.BytesIO()
    page = landscape(A4)
    doc = SimpleDocTemplate(buf, pagesize=page, leftMargin=1.2 * cm, rightMargin=1.2 * cm, topMargin=1.2 * cm,
                            bottomMargin=1.4 * cm, title=result.title, author=settings.APP_NAME)
    styles = getSampleStyleSheet()
    bangla, _ = bangla_font_status()
    variants = {}

    def para(markup, style, plain_text=None):
        """Paragraph; when the text contains Bangla, the same style in Hind Siliguri with shaping (slightly taller lines
        for the vowel signs above and below the letters)."""
        if bangla and has_bangla(plain_text if plain_text is not None else markup):
            if style.name not in variants:
                bold = "Bold" in style.fontName
                variants[style.name] = ParagraphStyle(f"{style.name}-bn", parent=style, shaping=1,
                                                      fontName=BANGLA_FONT_BOLD if bold else BANGLA_FONT,
                                                      leading=max(style.leading, style.fontSize * 1.45))
            style = variants[style.name]
        return Paragraph(markup, style)

    cell = ParagraphStyle("cell", parent=styles["BodyText"], fontSize=7.5, leading=9)
    from reportlab.lib.utils import simpleSplit
    from reportlab.pdfbase.pdfmetrics import stringWidth

    def body_cell(text, width):
        """A table cell as plain (pre-wrapped) text in the cell font; a Paragraph only when that cannot match it:
        Bangla (needs shaping) or a word wider than the column (a Paragraph splits it). One Paragraph per cell made a
        2,000-row PDF take seconds (audit PERF-001, Dec 2026); plain cells use the same font, size and line height
        (table style below) and the same greedy line breaks, with whitespace collapsed as a Paragraph does."""
        text = " ".join(text.split())
        room = width - 2 * CELL_PADDING
        if not (bangla and has_bangla(text)):
            try:
                text.encode("cp1252")  # characters the standard PDF font can draw (as in a Paragraph)
            except UnicodeEncodeError:
                return para(escape(text), cell)
            lines = simpleSplit(text, cell.fontName, cell.fontSize, room) or [""]
            if all(stringWidth(line, cell.fontName, cell.fontSize) <= room for line in lines):
                return "\n".join(lines)
        return para(escape(text), cell)
    head = ParagraphStyle("head", parent=cell, textColor=colors.white, fontName="Helvetica-Bold")
    small = ParagraphStyle("small", parent=styles["BodyText"], fontSize=8.5, textColor=colors.HexColor("#555555"))
    brand = colors.HexColor("#4F46E5")
    logo = Path(settings.BASE_DIR) / "static" / "img" / "titas-logo-128.png"
    brand_style = ParagraphStyle("brand", parent=styles["BodyText"], fontSize=9, leading=11, textColor=colors.HexColor("#475569"))
    brand_text = para(f"<b>{escape(settings.APP_NAME)}</b><br/>{escape(settings.ORG_NAME)}", brand_style)
    if logo.exists():
        from reportlab.platypus import Image as RLImage
        brand_row = Table([[RLImage(str(logo), width=1.1 * cm, height=1.1 * cm), brand_text]], colWidths=[1.4 * cm, None], hAlign="LEFT")
        brand_row.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "MIDDLE"), ("LEFTPADDING", (0, 0), (-1, -1), 0)]))
    else:
        brand_row = brand_text
    story = [brand_row, Spacer(1, 0.3 * cm), para(escape(result.title), styles["Title"]),
             Paragraph(escape(f"Generated {timezone.localtime(result.generated_at):%d %b %Y %H:%M}"), small)]
    for line in result.filters:
        story.append(para(escape(line), small))
    story.append(Spacer(1, 0.4 * cm))
    if result.summary:
        data = [[para(f"<b>{escape(label)}</b>", cell) for label, _, _ in result.summary],
                [para(escape(display(value, kind)), cell) for _, value, kind in result.summary]]
        t = Table(data, hAlign="LEFT")
        t.setStyle(TableStyle([("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#DDDDDD")),
                               ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EEF2FF")),
                               ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#DDDDDD"))]))
        story += [t, Spacer(1, 0.4 * cm)]

    usable = page[0] - doc.leftMargin - doc.rightMargin
    for section in result.sections:
        story.append(para(escape(section.title), styles["Heading3"]))
        rows = section.rows
        note = section.note
        if len(rows) > PDF_MAX_ROWS:
            rows = rows[:PDF_MAX_ROWS]
            note = (note + " " if note else "") + f"The PDF lists the first {PDF_MAX_ROWS:,} rows; use the Excel export for all rows."
        if not rows:
            story += [Paragraph("No data for the selected filters.", small), Spacer(1, 0.3 * cm)]
            continue
        weights = [WIDTH_WEIGHT.get(c.kind, 2) for c in section.columns]
        widths = [usable * w / sum(weights) for w in weights]
        data = [[para(escape(c.label), head) for c in section.columns]]
        for row in rows + ([section.totals] if section.totals else []):
            data.append([body_cell(display(v, c.kind), w) for v, c, w in zip(row, section.columns, widths)])
        t = LongTable(data, colWidths=widths, repeatRows=1)
        style = [("BACKGROUND", (0, 0), (-1, 0), brand), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                 ("FONT", (0, 1), (-1, -1), cell.fontName, cell.fontSize, cell.leading),
                 ("LEFTPADDING", (0, 0), (-1, -1), CELL_PADDING), ("RIGHTPADDING", (0, 0), (-1, -1), CELL_PADDING),
                 ("GRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#DDDDDD")),
                 ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#F7F7FB")])]
        if section.totals:
            style.append(("BACKGROUND", (0, -1), (-1, -1), colors.HexColor("#EEF2FF")))
        t.setStyle(TableStyle(style))
        story.append(t)
        if note:
            story.append(para(escape(note), small))
        story.append(Spacer(1, 0.4 * cm))

    foot_text = f"{settings.APP_NAME} | {result.title}"
    foot_style = ParagraphStyle("foot", fontName="Helvetica", fontSize=7.5, leading=9, textColor=colors.HexColor("#777777"))

    def footer(canvas, document):
        canvas.saveState()
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(colors.HexColor("#777777"))
        if bangla and has_bangla(foot_text):  # canvas.drawString cannot shape: draw a one-line paragraph instead
            p = para(escape(foot_text), foot_style)
            p.wrapOn(canvas, usable * 0.8, 1 * cm)
            p.drawOn(canvas, doc.leftMargin, 0.7 * cm - 2)
        else:
            canvas.drawString(doc.leftMargin, 0.7 * cm, foot_text)
        canvas.drawRightString(page[0] - doc.rightMargin, 0.7 * cm, f"Page {document.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return buf.getvalue()
