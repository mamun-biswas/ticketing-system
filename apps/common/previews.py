"""Server-side previews of uploaded files that browsers cannot show by themselves (Word, Excel, PowerPoint, CSV).

Two ways, chosen per file:
1. **LibreOffice** (if installed on the server, `PREVIEW_LIBREOFFICE`): Office files are converted to PDF once and the
   PDF is cached under MEDIA_ROOT/previews/ - looks exactly like the document; also covers old .doc/.xls/.ppt.
2. **Built in** (pure Python, always available): .docx -> HTML (mammoth), .xlsx (openpyxl) / .xls (xlrd) / .csv ->
   tables, .pptx -> slide titles, text, tables and pictures (python-pptx). Old .doc/.ppt need LibreOffice.

All output is shown in a sandboxed frame (no scripts) and every value is HTML-escaped; Word output is cleaned (links
made inert, only image data URIs kept). Size guards protect against oversized or "zip bomb" files.
"""
import base64
import csv
import io
import logging
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from django.conf import settings

logger = logging.getLogger(__name__)

OFFICE = {".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt"}
BUILT_IN = {".docx", ".xlsx", ".xls", ".pptx", ".csv"}
MAX_ROWS, MAX_COLS, MAX_SHEETS = 500, 50, 10
MAX_IMAGE_BYTES, MAX_IMAGES_TOTAL = 3 * 1024 * 1024, 15 * 1024 * 1024
MAX_UNZIPPED = 300 * 1024 * 1024
MAX_ZIP_ENTRIES = 20000
WINDOWS_PATHS = (r"C:\Program Files\LibreOffice\program\soffice.exe",
                 r"C:\Program Files (x86)\LibreOffice\program\soffice.exe")
BROWSER_IMAGES = {"image/png", "image/jpeg", "image/gif", "image/bmp", "image/webp"}


class PreviewError(Exception):
    """The file cannot be previewed; the message is shown to the user."""


# ------------------------------------------------------------------ LibreOffice
def libreoffice():
    """Path of soffice, or '' when Office conversion is not available.

    PREVIEW_LIBREOFFICE: 'auto' (default: PATH, then the usual Windows install folders), 'off', or a full path.
    """
    setting = (getattr(settings, "PREVIEW_LIBREOFFICE", "auto") or "auto").strip()
    if setting.lower() in ("off", "false", "0", "no"):
        return ""
    if setting.lower() != "auto":
        return setting if os.path.isfile(setting) else ""
    found = shutil.which("soffice") or shutil.which("libreoffice")
    if found:
        return found
    return next((p for p in WINDOWS_PATHS if os.path.isfile(p)), "")


def cached_pdf_path(key):
    return Path(settings.MEDIA_ROOT) / "previews" / f"{key}.pdf"


def office_to_pdf(source_path, key):
    """Convert an Office file to PDF with LibreOffice (cached by `key`). Returns the PDF path or raises PreviewError."""
    target = cached_pdf_path(key)
    if target.is_file() and target.stat().st_size > 0:
        return target
    soffice = libreoffice()
    if not soffice:
        raise PreviewError("LibreOffice is not installed on the server.")
    ext = Path(source_path).suffix.lower()
    with tempfile.TemporaryDirectory(prefix="tv-preview-") as tmp:
        src = Path(tmp) / f"source{ext}"
        shutil.copyfile(source_path, src)
        profile = (Path(tmp) / "profile").as_uri()  # own profile: parallel conversions do not block each other
        cmd = [soffice, f"-env:UserInstallation={profile}", "--headless", "--norestore", "--nolockcheck",
               "--nodefault", "--convert-to", "pdf", "--outdir", tmp, str(src)]
        try:
            subprocess.run(cmd, capture_output=True, timeout=getattr(settings, "PREVIEW_CONVERT_TIMEOUT", 90),
                           check=False)
        except subprocess.TimeoutExpired as exc:
            raise PreviewError("The document took too long to convert.") from exc
        except OSError as exc:
            logger.warning("LibreOffice could not be started: %s", exc)
            raise PreviewError("LibreOffice could not be started.") from exc
        produced = Path(tmp) / "source.pdf"
        if not produced.is_file() or produced.stat().st_size == 0:
            raise PreviewError("The document could not be converted.")
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_suffix(".part")
        shutil.copyfile(produced, partial)
        os.replace(partial, target)
    return target


# ------------------------------------------------------------------ built-in previews
@dataclass
class Table:
    title: str
    header: list
    rows: list
    note: str = ""


@dataclass
class Slide:
    number: int
    title: str
    paragraphs: list = field(default_factory=list)
    tables: list = field(default_factory=list)
    images: list = field(default_factory=list)


@dataclass
class Preview:
    kind: str  # "document" (html), "tables", "slides"
    html: str = ""
    tables: list = field(default_factory=list)
    slides: list = field(default_factory=list)
    notes: list = field(default_factory=list)


def check_zip(path):
    """Refuse damaged Office files and archives that would unpack to an enormous size."""
    try:
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
    except zipfile.BadZipFile as exc:
        raise PreviewError("The file is damaged or not a valid Office document.") from exc
    if len(infos) > MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > MAX_UNZIPPED:
        raise PreviewError("The document is too large to preview.")


def build_preview(path, ext):
    """Built-in preview for .docx/.xlsx/.xls/.pptx/.csv; raises PreviewError."""
    if ext in (".docx", ".xlsx", ".pptx"):
        check_zip(path)
    try:
        if ext == ".docx":
            return _docx(path)
        if ext == ".xlsx":
            return _xlsx(path)
        if ext == ".xls":
            return _xls(path)
        if ext == ".pptx":
            return _pptx(path)
        if ext == ".csv":
            return _csv(path)
    except PreviewError:
        raise
    except Exception as exc:  # damaged or unusual files: show a message, never a server error
        logger.info("Built-in preview failed for %s: %s", ext, exc)
        raise PreviewError("The file could not be read for a preview.") from exc
    raise PreviewError("This file type has no built-in preview.")


class _ImageBudget:
    def __init__(self):
        self.used = 0
        self.skipped = 0

    def data_uri(self, blob, content_type):
        if content_type not in BROWSER_IMAGES or len(blob) > MAX_IMAGE_BYTES or self.used + len(blob) > MAX_IMAGES_TOTAL:
            self.skipped += 1
            return ""
        self.used += len(blob)
        return f"data:{content_type};base64,{base64.b64encode(blob).decode('ascii')}"


_HREF = re.compile(r'\s(?:href|src)="(?!data:image/(?:png|jpeg|gif|bmp|webp);base64,)[^"]*"', re.I)


def _docx(path):
    import mammoth

    budget = _ImageBudget()

    def image(img):
        with img.open() as fh:
            uri = budget.data_uri(fh.read(), img.content_type)
        return {"src": uri, "alt": img.alt_text or ("Image not shown in the preview" if not uri else "")}

    with open(path, "rb") as fh:
        result = mammoth.convert_to_html(fh, convert_image=mammoth.images.img_element(image))
    html = _HREF.sub("", result.value)  # links are shown as text only; images only as inline data
    notes = []
    if budget.skipped:
        notes.append(f"{budget.skipped} image(s) are not shown (too large or an unsupported format).")
    if not html.strip():
        notes.append("The document has no text to show.")
    notes.append("Simplified preview: layout, fonts and page breaks may differ from Word.")
    return Preview("document", html=html, notes=notes)


def _cell(value):
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        text = value.isoformat(sep=" ") if hasattr(value, "hour") else value.isoformat()
        return text[:-9] if text.endswith(" 00:00:00") else text
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _limited(rows_iter, total_rows=None):
    """First MAX_ROWS rows / MAX_COLS columns as text, trailing empty cells and rows removed, rows padded."""
    rows, truncated_cols, more_rows = [], False, False
    for i, row in enumerate(rows_iter):
        if i >= MAX_ROWS:
            more_rows = True
            break
        values = [_cell(v) for v in row]
        while values and values[-1] == "":
            values.pop()
        if len(values) > MAX_COLS:
            values, truncated_cols = values[:MAX_COLS], True
        rows.append(values)
    while rows and not any(rows[-1]):
        rows.pop()
    width = max((len(r) for r in rows), default=0)
    rows = [r + [""] * (width - len(r)) for r in rows]
    notes = []
    if total_rows is not None and total_rows > MAX_ROWS:
        notes.append(f"first {MAX_ROWS} of {total_rows} rows")
    elif more_rows:
        notes.append(f"first {MAX_ROWS} rows")
    if truncated_cols:
        notes.append(f"first {MAX_COLS} columns")
    return rows, ", ".join(notes)


def _tables_preview(sheets, total_sheets):
    tables = []
    for title, rows, note in sheets:
        header, body = (rows[0], rows[1:]) if rows else ([], [])
        tables.append(Table(title, header, body, note))
    notes = []
    if total_sheets > MAX_SHEETS:
        notes.append(f"Only the first {MAX_SHEETS} of {total_sheets} sheets are shown.")
    notes.append("Values only (no formulas, formatting or charts).")
    return Preview("tables", tables=tables, notes=notes)


def _xlsx(path):
    import openpyxl

    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        sheets = []
        for ws in wb.worksheets[:MAX_SHEETS]:
            total = ws.max_row
            rows, note = _limited(ws.iter_rows(values_only=True), total)
            sheets.append((ws.title, rows, note))
        return _tables_preview(sheets, len(wb.worksheets))
    finally:
        wb.close()


def _xls(path):
    import xlrd

    book = xlrd.open_workbook(path, on_demand=True)
    try:
        sheets = []
        for index in range(min(book.nsheets, MAX_SHEETS)):
            sh = book.sheet_by_index(index)

            def values(sh=sh):
                for r in range(min(sh.nrows, MAX_ROWS)):
                    out = []
                    for c in range(min(sh.ncols, MAX_COLS + 1)):
                        cell = sh.cell(r, c)
                        if cell.ctype == xlrd.XL_CELL_DATE:
                            out.append(xlrd.xldate.xldate_as_datetime(cell.value, book.datemode))
                        else:
                            out.append(cell.value)
                    yield out
            rows, note = _limited(values(), sh.nrows)
            sheets.append((sh.name, rows, note))
            book.unload_sheet(index)
        return _tables_preview(sheets, book.nsheets)
    finally:
        book.release_resources()


def _csv(path):
    with open(path, "rb") as fh:
        raw = fh.read(5 * 1024 * 1024)
    text = raw.decode("utf-8-sig", errors="replace")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rows, note = _limited(csv.reader(io.StringIO(text), dialect), None)
    preview = _tables_preview([("", rows, note)], 1)
    preview.notes = []
    return preview


def _pptx(path):
    from pptx import Presentation
    from pptx.enum.shapes import MSO_SHAPE_TYPE

    budget = _ImageBudget()
    prs = Presentation(path)
    slides = []

    def walk(shapes, slide):
        for shape in shapes:
            if shape.shape_type == MSO_SHAPE_TYPE.GROUP:
                walk(shape.shapes, slide)
                continue
            if getattr(shape, "has_table", False) and shape.has_table:
                rows = [[cell.text for cell in row.cells][:MAX_COLS] for row in list(shape.table.rows)[:MAX_ROWS]]
                slide.tables.append(Table("", rows[0] if rows else [], rows[1:]))
            elif shape.shape_type == MSO_SHAPE_TYPE.PICTURE:
                try:
                    uri = budget.data_uri(shape.image.blob, shape.image.content_type)
                except Exception:  # linked or damaged picture
                    uri = ""
                if uri:
                    slide.images.append(uri)
            elif getattr(shape, "has_text_frame", False) and shape.has_text_frame:
                if slide.title_shape_id == shape.shape_id:
                    continue
                for p in shape.text_frame.paragraphs:
                    text = "".join(r.text for r in p.runs).strip()
                    if text:
                        slide.paragraphs.append((p.level, text))

    for number, s in enumerate(prs.slides, start=1):
        title_shape = s.shapes.title
        slide = Slide(number, title_shape.text_frame.text.strip() if title_shape is not None and title_shape.has_text_frame else "")
        slide.title_shape_id = title_shape.shape_id if title_shape is not None else None
        walk(s.shapes, slide)
        slides.append(slide)
    notes = ["Simplified preview: text, tables and pictures of each slide (no layout, charts or animations)."]
    if budget.skipped:
        notes.append(f"{budget.skipped} picture(s) are not shown (too large or an unsupported format).")
    return Preview("slides", slides=slides, notes=notes)

