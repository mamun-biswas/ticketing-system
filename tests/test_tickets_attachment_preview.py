"""Preview of every ticket attachment type before downloading.

* PDF: sent inline, drawn in the page by pdf.js (static/vendor/pdfjs) - no browser PDF plug-in needed.
* Word/Excel/PowerPoint (also old .doc/.xls/.ppt): converted to PDF by LibreOffice when the server has it (cached),
  otherwise a built-in simplified HTML preview (.docx, .xlsx, .xls, .pptx, .csv); .doc/.ppt then show a message.

Built-in tests force PREVIEW_LIBREOFFICE="off"; the real LibreOffice test runs only where LibreOffice is installed.
Fixtures in tests/fixtures/ (sample.xls/.doc/.ppt) contain invented text only.
"""
import io
import shutil
import tempfile
import zipfile
from pathlib import Path
from unittest import mock, skipUnless

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.audit_logs.models import AuditLog
from apps.common import previews
from apps.common.uploads import validate_upload
from apps.tickets import services
from apps.tickets.models import Category

User = get_user_model()
PW = "Str0ng-Test-Pass!"
FIXTURES = Path(__file__).parent / "fixtures"
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


def docx_bytes(body_xml, extra=None):
    """A minimal valid .docx (Word) file with the given <w:body> content."""
    files = {
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        "_rels/.rels": '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>',
        "word/_rels/document.xml.rels": '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rLink" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" Target="javascript:alert(1)" TargetMode="External"/>'
        '</Relationships>',
        "word/document.xml": '<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><w:body>' + body_xml + "</w:body></w:document>",
    }
    files.update(extra or {})
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


SAMPLE_DOCX = docx_bytes(
    '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Upgrade plan</w:t></w:r></w:p>'
    '<w:p><w:r><w:t>Step one &lt;script&gt;alert(1)&lt;/script&gt;</w:t></w:r></w:p>'
    '<w:p><w:hyperlink r:id="rLink"><w:r><w:t>click here</w:t></w:r></w:hyperlink></w:p>')


def xlsx_bytes():
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Faults"
    ws.append(["Ticket", "Area", "Hours"])
    ws.append(["TKT-1", "<b>Billing</b>", 4])
    ws.append(["TKT-2", "=1+1", 2.5])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def pptx_bytes():
    from pptx import Presentation

    prs = Presentation()
    prs.core_properties.author = prs.core_properties.last_modified_by = "Test"
    slide = prs.slides.add_slide(prs.slide_layouts[1])
    slide.shapes.title.text = "Outage review"
    slide.placeholders[1].text = "Root cause: expired certificate"
    slide.shapes.add_picture(io.BytesIO(PNG), 0, 0)
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


class PreviewCase(TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.mkdtemp()
        cls._override = override_settings(MEDIA_ROOT=cls._tmp)
        cls._override.enable()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls._override.disable()
        shutil.rmtree(cls._tmp, ignore_errors=True)

    def setUp(self):
        self.req = make_user("req", "Requester")
        self.other = make_user("other", "Requester")
        category = Category.objects.filter(parent__isnull=True).first()
        self.ticket = services.create_ticket(actor=self.req, requester=self.req, title="T", description="D",
                                             category=category)
        self.client.login(username="req", password=PW)

    def attach(self, name, data):
        f = SimpleUploadedFile(name, data)
        return services._store_attachment(ticket=self.ticket, comment=None, upload=f, info=validate_upload(f),
                                          actor=self.req)

    def preview(self, attachment):
        return self.client.get(reverse("tickets:attachment_preview", args=[attachment.pk]))


@override_settings(PREVIEW_LIBREOFFICE="off")
class BuiltInPreviewTests(PreviewCase):
    def assert_sandboxed_html(self, r):
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "text/html; charset=utf-8")
        self.assertIn("sandbox", r["Content-Security-Policy"])
        self.assertIn("default-src 'none'", r["Content-Security-Policy"])
        self.assertEqual(r["X-Content-Type-Options"], "nosniff")
        self.assertNotIn("<script", r.content.decode().lower())

    def test_docx_as_html_with_dangerous_content_neutralised(self):
        r = self.preview(self.attach("plan.docx", SAMPLE_DOCX))
        self.assert_sandboxed_html(r)
        html = r.content.decode()
        self.assertIn("<h1>Upgrade plan</h1>", html)
        self.assertIn("Step one &lt;script&gt;alert(1)&lt;/script&gt;", html)  # text stays text
        self.assertIn("click here", html)
        self.assertNotIn("javascript:", html)  # links are made inert
        self.assertIn("Simplified preview", html)

    def test_docx_images_inline_only(self):
        rels = ('<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                '<Relationship Id="rImg" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/image" Target="media/p.png"/></Relationships>')
        drawing = ('<w:p><w:r><w:drawing><wp:inline xmlns:wp="http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing">'
                   '<wp:extent cx="9525" cy="9525"/><wp:docPr id="1" name="p" descr="Error dialog"/>'
                   '<a:graphic xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><a:graphicData uri="http://schemas.openxmlformats.org/drawingml/2006/picture">'
                   '<pic:pic xmlns:pic="http://schemas.openxmlformats.org/drawingml/2006/picture"><pic:nvPicPr><pic:cNvPr id="0" name="p"/><pic:cNvPicPr/></pic:nvPicPr>'
                   '<pic:blipFill><a:blip r:embed="rImg"/></pic:blipFill><pic:spPr/></pic:pic></a:graphicData></a:graphic></wp:inline></w:drawing></w:r></w:p>')
        data = docx_bytes(drawing, {"word/_rels/document.xml.rels": rels, "word/media/p.png": PNG})
        html = self.preview(self.attach("shot.docx", data)).content.decode()
        self.assertIn('src="data:image/png;base64,', html)
        self.assertIn('alt="Error dialog"', html)

    def test_xlsx_values_as_escaped_table(self):
        r = self.preview(self.attach("faults.xlsx", xlsx_bytes()))
        self.assert_sandboxed_html(r)
        html = r.content.decode()
        self.assertIn("Faults", html)
        self.assertIn("<th scope=\"col\">Ticket</th>", html)
        self.assertIn("&lt;b&gt;Billing&lt;/b&gt;", html)  # cell text is escaped
        self.assertIn("<td>2.5</td>", html)
        self.assertNotIn("=1+1", html)  # formulas are never evaluated; only values Excel saved are shown

    def test_old_excel_xls(self):
        r = self.preview(self.attach("faults.xls", (FIXTURES / "sample.xls").read_bytes()))
        self.assert_sandboxed_html(r)
        self.assertIn("Billing module", r.content.decode())

    def test_pptx_slides(self):
        r = self.preview(self.attach("review.pptx", pptx_bytes()))
        self.assert_sandboxed_html(r)
        html = r.content.decode()
        self.assertIn("Slide 1", html)
        self.assertIn("<h2>Outage review</h2>", html)
        self.assertIn("Root cause: expired certificate", html)
        self.assertIn('src="data:image/png;base64,', html)

    def test_csv_with_semicolons_and_bangla(self):
        data = "নাম;সংখ্যা\nমিটার;5\n".encode()
        html = self.preview(self.attach("data.csv", data)).content.decode()
        self.assertIn("<th scope=\"col\">নাম</th>", html)
        self.assertIn("<td>মিটার</td>", html)

    def test_large_sheet_is_limited(self):
        rows = "\n".join(f"{i},x" for i in range(previews.MAX_ROWS + 50)).encode()
        html = self.preview(self.attach("big.csv", rows)).content.decode()
        self.assertIn(f"first {previews.MAX_ROWS} rows", html)
        self.assertEqual(html.count("<tr>"), previews.MAX_ROWS)  # header row + 499 body rows

    def test_old_word_and_powerpoint_need_libreoffice(self):
        for name in ("sample.doc", "sample.ppt"):
            r = self.preview(self.attach(name, (FIXTURES / name).read_bytes()))
            self.assert_sandboxed_html(r)
            self.assertContains(r, "can only be previewed when LibreOffice is installed")

    def test_damaged_and_zip_bomb_files_give_a_message(self):
        r = self.preview(self.attach("broken.xlsx", b"PK\x03\x04" + b"\x00" * 64))
        self.assertContains(r, "This file cannot be previewed")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("word/document.xml", b"0" * (previews.MAX_UNZIPPED + 1))
        r = self.preview(self.attach("bomb.docx", buf.getvalue()))
        self.assertContains(r, "too large to preview")

    def test_preview_audited_and_access_rules(self):
        attachment = self.attach("faults.xlsx", xlsx_bytes())
        self.preview(attachment)
        entry = AuditLog.objects.filter(action="download").latest("id")
        self.assertEqual(entry.changes, {"file": [None, "faults.xlsx"], "mode": [None, "preview"]})
        self.client.login(username="other", password=PW)
        self.assertEqual(self.preview(attachment).status_code, 404)

    def test_every_attachment_gets_icon_and_preview_link(self):
        for name, data in (("plan.docx", SAMPLE_DOCX), ("faults.xlsx", xlsx_bytes()), ("review.pptx", pptx_bytes())):
            self.attach(name, data)
        page = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk])).content.decode()
        self.assertEqual(page.count('data-preview="document"'), 6)  # name link + eye button per file
        self.assertIn("icon-file-spreadsheet", page)
        self.assertIn("icon-presentation", page)
        self.assertIn("vendor/pdfjs/pdf.min.mjs", page)  # the dialog knows where pdf.js is


class LibreOfficeConversionTests(PreviewCase):
    """Conversion path with a stand-in for LibreOffice (always runs) and with the real one (if installed)."""

    def fake_soffice(self, cmd, **kwargs):
        outdir = cmd[cmd.index("--outdir") + 1]
        Path(outdir, "source.pdf").write_bytes(b"%PDF-1.4\n% converted\n%%EOF")
        self.calls += 1
        return mock.Mock(returncode=0)

    def test_office_file_converted_once_and_served_as_pdf(self):
        self.calls = 0
        attachment = self.attach("plan.docx", SAMPLE_DOCX)
        with mock.patch.object(previews, "libreoffice", return_value="/opt/soffice"), \
                mock.patch.object(previews.subprocess, "run", side_effect=self.fake_soffice) as run:
            first = self.preview(attachment)
            second = self.preview(attachment)
        self.assertEqual(first["Content-Type"], "application/pdf")
        self.assertTrue(first["Content-Disposition"].startswith('inline; filename="plan.pdf"'))
        self.assertNotIn("Content-Security-Policy", first)
        self.assertEqual(b"".join(second.streaming_content)[:8], b"%PDF-1.4")
        self.assertEqual(self.calls, 1)  # cached for the second preview
        cmd = run.call_args[0][0]
        self.assertEqual(cmd[0], "/opt/soffice")
        self.assertIn("--headless", cmd)
        self.assertTrue(any(a.startswith("-env:UserInstallation=file://") for a in cmd))  # own profile per run
        # the cache name also holds the stored file's random name (audit SEC-013, Dec 2026)
        stored = Path(attachment.file.name).stem
        self.assertTrue((Path(settings.MEDIA_ROOT) / "previews" / f"ticket-attachment-{attachment.pk}-{stored}.pdf").is_file())

    def test_failed_conversion_falls_back_to_built_in_preview(self):
        attachment = self.attach("faults.xlsx", xlsx_bytes())
        with mock.patch.object(previews, "libreoffice", return_value="/opt/soffice"), \
                mock.patch.object(previews.subprocess, "run", side_effect=previews.subprocess.TimeoutExpired("x", 1)):
            r = self.preview(attachment)
        self.assertEqual(r["Content-Type"], "text/html; charset=utf-8")
        self.assertIn("Faults", r.content.decode())
        self.assertIn("Exact preview not available (The document took too long to convert)", r.content.decode())
        self.assertNotIn("This file cannot be previewed", r.content.decode())

    def test_failed_conversion_of_old_word_shows_reason(self):
        attachment = self.attach("old.doc", (FIXTURES / "sample.doc").read_bytes())
        with mock.patch.object(previews, "libreoffice", return_value="/opt/soffice"), \
                mock.patch.object(previews.subprocess, "run", return_value=mock.Mock(returncode=1)):
            r = self.preview(attachment)
        self.assertContains(r, "The document could not be converted.")

    def test_libreoffice_setting(self):
        with override_settings(PREVIEW_LIBREOFFICE="off"):
            self.assertEqual(previews.libreoffice(), "")
        with override_settings(PREVIEW_LIBREOFFICE="/no/such/soffice"):
            self.assertEqual(previews.libreoffice(), "")
        with override_settings(PREVIEW_LIBREOFFICE="auto"), mock.patch.object(previews.shutil, "which", return_value=None), \
                mock.patch.object(previews.os.path, "isfile", return_value=False):
            self.assertEqual(previews.libreoffice(), "")

    @skipUnless(shutil.which("soffice"), "LibreOffice is not installed here")
    @override_settings(PREVIEW_LIBREOFFICE="auto")
    def test_real_libreoffice_converts_all_office_types(self):
        files = {"plan.docx": SAMPLE_DOCX, "faults.xlsx": xlsx_bytes(), "review.pptx": pptx_bytes(),
                 "old.doc": (FIXTURES / "sample.doc").read_bytes(), "old.xls": (FIXTURES / "sample.xls").read_bytes(),
                 "old.ppt": (FIXTURES / "sample.ppt").read_bytes()}
        for name, data in files.items():
            r = self.preview(self.attach(name, data))
            self.assertEqual(r["Content-Type"], "application/pdf", name)
            self.assertEqual(b"".join(r.streaming_content)[:5], b"%PDF-", name)


class PreviewSetupTests(TestCase):
    def test_pdfjs_is_bundled(self):
        base = Path(settings.BASE_DIR) / "static" / "vendor" / "pdfjs"
        for name in ("pdf.min.mjs", "pdf.worker.min.mjs", "LICENSE", "cmaps", "standard_fonts", "wasm"):
            self.assertTrue((base / name).exists(), name)

    def test_module_files_have_javascript_type(self):
        import mimetypes

        self.assertEqual(mimetypes.guess_type("pdf.min.mjs")[0], "text/javascript")
        self.assertEqual(mimetypes.guess_type("x.wasm")[0], "application/wasm")

    @override_settings(MEDIA_ROOT=tempfile.gettempdir())
    def test_backups_skip_regenerable_previews(self):
        from apps.operations.services import _zip_media

        with tempfile.TemporaryDirectory() as media, tempfile.TemporaryDirectory() as out:
            Path(media, "ticket_attachments").mkdir()
            Path(media, "ticket_attachments", "a.pdf").write_bytes(b"x")
            Path(media, "previews").mkdir()
            Path(media, "previews", "ticket-attachment-1.pdf").write_bytes(b"y")
            count = _zip_media(Path(media), Path(out, "m.zip"))
            with zipfile.ZipFile(Path(out, "m.zip")) as zf:
                self.assertEqual((count, zf.namelist()), (1, ["ticket_attachments/a.pdf"]))
