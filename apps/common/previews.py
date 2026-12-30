"""Server-side previews of uploaded files that browsers cannot show by themselves (Word, Excel, PowerPoint, CSV).

Two ways, chosen per file:
1. **LibreOffice** (if installed on the server, `PREVIEW_LIBREOFFICE`): Office files are converted to PDF once and the
   PDF is cached under MEDIA_ROOT/previews/ - looks exactly like the document; also covers old .doc/.xls/.ppt.
2. **Built in** (pure Python, always available): .docx -> HTML (mammoth), .xlsx (openpyxl) / .xls (xlrd) / .csv ->
   tables, .pptx -> slide titles, text, tables and pictures (python-pptx). Old .doc/.ppt need LibreOffice.

All output is shown in a sandboxed frame (no scripts) and every value is HTML-escaped; Word output is cleaned (links
made inert, only image data URIs kept). Size guards protect against oversized or "zip bomb" files.

Resource limits (audit SEC-009, Dec 2026): a small but highly compressed file used to cost minutes of CPU and
gigabytes of memory - in the web server process (built-in preview: a 1 MB .docx with 280 MB of text, 93 s, 5.8 GB) and
in LibreOffice (174 KB file: 2.5 GB, still running after 95 s). Now (`check_package_limits`), before either converter
starts: every XML part is at most PREVIEW_MAX_PART_MB (default 5 - about 1,000 pages of Word text, 4 s) and a package
at most PREVIEW_MAX_UNZIPPED_MB (default 100) unpacked. Only the built-in Excel preview may read larger sheets, because
it streams them and reads the first rows only - if the sheet states its size (without it, reading scans the whole
sheet). Pictures are read only up to the picture limit, the generated page is capped, at most PREVIEW_MAX_BUILTIN
built-in previews run at the same time, and a LibreOffice conversion that timed out is remembered for a day (same
stored file), so asking again does not occupy a conversion slot for another full timeout.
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
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

from django.conf import settings

logger = logging.getLogger(__name__)

OFFICE = {".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt"}
BUILT_IN = {".docx", ".xlsx", ".xls", ".pptx", ".csv"}
MAX_ROWS, MAX_COLS, MAX_SHEETS = 500, 50, 10
MAX_IMAGE_BYTES, MAX_IMAGES_TOTAL = 3 * 1024 * 1024, 15 * 1024 * 1024
MAX_UNZIPPED = 300 * 1024 * 1024  # absolute ceiling for any Office package (streamed Excel sheets included)
MAX_ZIP_ENTRIES = 20000
MAX_HTML = 25 * 1024 * 1024  # generated Word preview page (text + pictures within the picture budget)
TIMEOUT_MEMORY = 24 * 60 * 60  # seconds a "took too long to convert" result is remembered
XML_PARTS = (".xml", ".rels", ".vml")
_SHEET = re.compile(r"^xl/worksheets/[^/]+\.xml$", re.I)
_DIMENSION = re.compile(rb"<(?:\w+:)?dimension\b")
WINDOWS_PATHS = (r"C:\Program Files\LibreOffice\program\soffice.exe",
                 r"C:\Program Files (x86)\LibreOffice\program\soffice.exe")
BROWSER_IMAGES = {"image/png", "image/jpeg", "image/gif", "image/bmp", "image/webp"}


class PreviewError(Exception):
    """The file cannot be previewed; the message is shown to the user."""


TOO_LARGE = "The document is too large to preview."


class DamagedPackage(PreviewError):
    """Not a readable zip package (LibreOffice may still be able to repair and convert it)."""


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


_conversion_slots = None
_slots_lock = threading.Lock()


def conversion_slots():
    """Process-wide limit of simultaneous LibreOffice conversions (PREVIEW_MAX_CONVERSIONS, audit PERF-006).

    Each conversion is a separate LibreOffice process that can use a whole CPU core and a few hundred MB of memory for
    up to PREVIEW_CONVERT_TIMEOUT seconds; without a limit, a few people opening new Word/Excel previews at once could
    take the whole server."""
    global _conversion_slots
    with _slots_lock:
        if _conversion_slots is None:
            _conversion_slots = threading.BoundedSemaphore(getattr(settings, "PREVIEW_MAX_CONVERSIONS", 2))
        return _conversion_slots


def _cached(target):
    return target.is_file() and target.stat().st_size > 0


def _timeout_marker(target):
    return target.with_name(target.name + ".timeout")


def _timed_out_recently(target, source_path):
    """True when converting this very file (same stored file name) timed out within TIMEOUT_MEMORY."""
    marker = _timeout_marker(target)
    try:
        return (time.time() - marker.stat().st_mtime < TIMEOUT_MEMORY
                and marker.read_text(encoding="utf-8") == os.path.basename(source_path))
    except OSError:
        return False


def office_to_pdf(source_path, key):
    """Convert an Office file to PDF with LibreOffice (cached by `key`). Returns the PDF path or raises PreviewError."""
    target = cached_pdf_path(key)
    if _cached(target):
        return target
    soffice = libreoffice()
    if not soffice:
        raise PreviewError("LibreOffice is not installed on the server.")
    if _timed_out_recently(target, source_path):  # same message as the first time, without another full timeout (SEC-009)
        raise PreviewError(CONVERT_TIMEOUT)
    ext = Path(source_path).suffix.lower()
    if ext in (".docx", ".xlsx", ".pptx"):
        try:
            check_package_limits(source_path, ext, stream_sheets=False)
        except DamagedPackage:
            pass  # unchanged: LibreOffice may repair a damaged file (its own timeout and the slots still apply)
    slots = conversion_slots()
    if not slots.acquire(timeout=getattr(settings, "PREVIEW_QUEUE_WAIT", 15)):
        raise PreviewError("The server is busy converting other documents")
    try:
        if _cached(target):  # converted by another request while this one waited
            return target
        return _convert(soffice, source_path, target)
    finally:
        slots.release()


CONVERT_TIMEOUT = "The document took too long to convert."


def _convert(soffice, source_path, target):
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
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                _timeout_marker(target).write_text(os.path.basename(source_path), encoding="utf-8")
            except OSError:
                pass
            raise PreviewError(CONVERT_TIMEOUT) from exc
        except OSError as exc:
            logger.warning("LibreOffice could not be started: %s", exc)
            raise PreviewError("LibreOffice could not be started.") from exc
        produced = Path(tmp) / "source.pdf"
        if not produced.is_file() or produced.stat().st_size == 0:
            raise PreviewError("The document could not be converted.")
        target.parent.mkdir(parents=True, exist_ok=True)
        # own temporary name per conversion: two processes converting the same file never write the same file
        partial = target.with_name(f"{target.name}.{uuid.uuid4().hex}.part")
        try:
            shutil.copyfile(produced, partial)
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)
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
        raise DamagedPackage("The file is damaged or not a valid Office document.") from exc
    if len(infos) > MAX_ZIP_ENTRIES or sum(i.file_size for i in infos) > MAX_UNZIPPED:
        raise PreviewError(TOO_LARGE)


def _mb_setting(name, default):
    return max(1, int(getattr(settings, name, default))) * 1024 * 1024


def check_package_limits(path, ext, *, stream_sheets):
    """Refuse (quickly, without unpacking) Office files whose preview would need too much memory/CPU (SEC-009).

    - every XML part (Word body, styles, slides, sheets, shared strings...) <= PREVIEW_MAX_PART_MB;
    - the whole unpacked package <= PREVIEW_MAX_UNZIPPED_MB;
    - `stream_sheets` (built-in Excel preview only): worksheets are streamed and only the first rows are read, so large
      sheets do not count - if they state their size (`<dimension>` before the data); without it the reader scans the
      whole sheet, so it must be small too. LibreOffice converts every sheet, so for it they always count.
    """
    check_zip(path)
    max_part = _mb_setting("PREVIEW_MAX_PART_MB", 5)
    max_total = _mb_setting("PREVIEW_MAX_UNZIPPED_MB", 100)
    with zipfile.ZipFile(path) as zf:
        infos = zf.infolist()
        streamed = set()
        if stream_sheets and ext == ".xlsx":
            streamed = {i.filename for i in infos if _SHEET.match(i.filename) and _states_size(zf, i)}
        if sum(i.file_size for i in infos if i.filename not in streamed) > max_total:
            raise PreviewError(TOO_LARGE)
        for info in infos:
            if info.file_size > max_part and info.filename.lower().endswith(XML_PARTS) and info.filename not in streamed:
                raise PreviewError(TOO_LARGE)


def _states_size(zf, info):
    with zf.open(info) as fh:
        head = fh.read(64 * 1024)
    data_at = head.find(b"sheetData")
    found = _DIMENSION.search(head)
    return bool(found) and (data_at == -1 or found.start() < data_at)


_builtin_slots = None


def builtin_slots():
    """Process-wide limit of simultaneous built-in previews (PREVIEW_MAX_BUILTIN, SEC-009): each runs in the web server
    process itself, so a few at once could otherwise take all memory and CPU."""
    global _builtin_slots
    with _slots_lock:
        if _builtin_slots is None:
            _builtin_slots = threading.BoundedSemaphore(max(1, getattr(settings, "PREVIEW_MAX_BUILTIN", 2)))
        return _builtin_slots


def build_preview(path, ext):
    """Built-in preview for .docx/.xlsx/.xls/.pptx/.csv; raises PreviewError."""
    if ext in (".docx", ".xlsx", ".pptx"):
        check_package_limits(path, ext, stream_sheets=True)
    slots = builtin_slots()
    if not slots.acquire(timeout=getattr(settings, "PREVIEW_QUEUE_WAIT", 15)):
        raise PreviewError("The server is busy creating other previews. Try again in a moment, or download the file.")
    try:
        return _build(path, ext)
    finally:
        slots.release()


def _build(path, ext):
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
            blob = fh.read(MAX_IMAGE_BYTES + 1)  # never more than one picture's limit in memory (SEC-009)
        uri = budget.data_uri(blob, img.content_type)
        return {"src": uri, "alt": img.alt_text or ("Image not shown in the preview" if not uri else "")}

    with open(path, "rb") as fh:
        result = mammoth.convert_to_html(fh, convert_image=mammoth.images.img_element(image))
    if len(result.value) > MAX_HTML:
        raise PreviewError(TOO_LARGE)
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

