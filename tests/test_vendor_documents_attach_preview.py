"""Vendor documents: 25 MB per file, pasted screenshots and viewing without downloading (owner request 14 Dec 2026).

* The size limit is VENDOR_DOCUMENT_MAX_BYTES (env VENDOR_DOCUMENT_MAX_MB, default 25 MB; was 10 MB).
* The upload form uses the same drop zone / paste / file list script as ticket attachments (static/js/attachments.js),
  in single-file mode: one document = one file.
* Every stored document can be viewed in the page (`vendors:document_preview`) with the same access rules as the
  download (view_vendordocument; confidential documents only with view_confidential_document, otherwise 404) and an
  audited DOWNLOAD entry marked `mode: preview`.
"""
import io
import shutil
import tempfile
import zipfile
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.audit_logs.models import AuditAction, AuditLog
from apps.vendors.forms import VendorDocumentForm
from apps.vendors.models import Vendor, VendorContract, VendorDocument

PW = "Str0ng-Test-Pass!"
MB = 1024 * 1024
PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")
DOCX_PARTS = {
    "[Content_Types].xml": '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                           '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                           '<Default Extension="xml" ContentType="application/xml"/>'
                           '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
    "_rels/.rels": '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>',
    "word/document.xml": '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
                         '<w:p><w:r><w:t>Service terms for the example vendor</w:t></w:r></w:p></w:body></w:document>',
}
ROOT = Path(settings.BASE_DIR)


def docx():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in DOCX_PARTS.items():
            z.writestr(name, text)
    return buf.getvalue()


def upload(name="agreement.pdf", data=PDF):
    return SimpleUploadedFile(name, data, content_type="application/octet-stream")


def make_user(username, role):
    user = get_user_model().objects.create_user(username, f"{username}@example.test", PW)
    user.groups.add(Group.objects.get(name=role))
    return user


class VendorDocTestCase(TestCase):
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
        self.vm = make_user("doc.vm", "Vendor Manager")
        self.auditor = make_user("doc.auditor", "Auditor")
        self.manager = make_user("doc.manager", "Ticket Manager")     # no vendor-document permission
        self.requester = make_user("doc.requester", "Requester")
        self.vendor = Vendor.objects.create(name="Example Vendor Ltd")
        self.contract = VendorContract.objects.create(vendor=self.vendor, contract_no="EX-1", title="Support",
                                                      start_date="2026-01-01", end_date="2027-12-31", status="active")

    def doc(self, name="agreement.pdf", data=PDF, title="Agreement", **kw):
        return VendorDocument.objects.create(vendor=self.vendor, title=title, file=upload(name, data), original_name=name,
                                             content_type="application/octet-stream", size=len(data), **kw)

    def post_doc(self, name="agreement.pdf", data=PDF, **extra):
        self.client.login(username="doc.vm", password=PW)
        return self.client.post(reverse("vendors:document_create", args=[self.vendor.pk]),
                                {"title": "Signed agreement", "doc_type": "contract", "contract": "", "description": "",
                                 "file": upload(name, data), **extra})


class SizeLimitTests(VendorDocTestCase):
    def test_default_limit_is_25_mb(self):
        self.assertEqual(settings.VENDOR_DOCUMENT_MAX_BYTES, 25 * MB)
        form = VendorDocumentForm(vendor=self.vendor, user=self.vm)
        self.assertEqual(form.max_mb, 25)
        self.assertIn("Max 25 MB", form.fields["file"].help_text)
        self.assertNotIn("10 MB", form.fields["file"].help_text)

    def test_file_over_10_mb_is_now_accepted(self):
        big = PDF + b"0" * (12 * MB)
        response = self.post_doc("large.pdf", big)
        self.assertRedirects(response, reverse("vendors:vendor_detail", args=[self.vendor.pk]))
        doc = VendorDocument.objects.get()
        self.assertEqual(doc.size, len(big))
        self.assertEqual(doc.original_name, "large.pdf")

    def test_file_over_the_limit_is_refused_and_nothing_saved(self):
        with override_settings(VENDOR_DOCUMENT_MAX_BYTES=1 * MB):
            response = self.post_doc("large.pdf", PDF + b"0" * (2 * MB))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "too large (maximum 1 MB per file)")
        self.assertFalse(VendorDocument.objects.exists())
        self.assertFalse(AuditLog.objects.filter(content_type__model="vendordocument").exists())

    def test_limit_follows_the_setting(self):
        with override_settings(VENDOR_DOCUMENT_MAX_BYTES=30 * MB):
            form = VendorDocumentForm(vendor=self.vendor, user=self.vm)
            self.assertEqual(form.fields["file"].widget.attrs["data-max-bytes"], 30 * MB)
            self.assertIn("Max 30 MB", form.fields["file"].help_text)

    def test_other_upload_rules_unchanged(self):
        for name, data in [("run.exe", b"MZ.."), ("fake.pdf", b"MZ not a pdf"), ("page.html", b"<p>x</p>")]:
            self.assertEqual(self.post_doc(name, data).status_code, 200, name)
        self.assertFalse(VendorDocument.objects.exists())

    def test_env_example_files_document_the_setting(self):
        for name in (".env.example", ".env.production.example"):
            self.assertIn("VENDOR_DOCUMENT_MAX_MB", (ROOT / name).read_text(encoding="utf-8"), name)


class UploadFormTests(VendorDocTestCase):
    def test_form_uses_the_shared_paste_and_drop_script_in_single_file_mode(self):
        self.client.login(username="doc.vm", password=PW)
        html = self.client.get(reverse("vendors:document_create", args=[self.vendor.pk])).content.decode()
        self.assertIn("data-attach", html)
        self.assertIn('data-max-files="1"', html)
        self.assertIn(f'data-max-bytes="{25 * MB}"', html)
        self.assertNotIn(" multiple", html.split('name="file"')[1].split(">")[0])  # one document = one file
        self.assertIn("paste a screenshot (Ctrl+V)", html)
        self.assertIn("data-attach-list", html)
        self.assertIn("js/attachments.js", html)
        self.assertIn('enctype="multipart/form-data"', html)
        self.assertNotIn("data-preview-modal", html)  # nothing stored yet - no preview dialog on the upload page

    def test_pasted_screenshot_is_saved_like_a_chosen_file(self):
        response = self.post_doc("screenshot-20261214-101530.png", PNG)
        self.assertRedirects(response, reverse("vendors:vendor_detail", args=[self.vendor.pk]))
        doc = VendorDocument.objects.get()
        self.assertEqual(doc.original_name, "screenshot-20261214-101530.png")
        self.assertEqual(doc.content_type, "image/png")
        self.assertTrue(doc.file.name.startswith(f"vendor_documents/{self.vendor.pk}/"))
        self.assertNotIn("screenshot", doc.file.name)  # random stored name

    def test_script_has_single_file_mode(self):
        js = (ROOT / "static/js/attachments.js").read_text(encoding="utf-8")
        self.assertIn("single = !input.multiple", js)
        self.assertIn("files = [newFiles[newFiles.length - 1]]", js)

    def test_edit_page_shows_the_current_file_with_view_and_download(self):
        doc = self.doc()
        self.client.login(username="doc.vm", password=PW)
        html = self.client.get(reverse("vendors:document_update", args=[doc.pk])).content.decode()
        self.assertIn(reverse("vendors:document_preview", args=[doc.pk]), html)
        self.assertIn(reverse("vendors:document_download", args=[doc.pk]), html)
        self.assertIn('data-preview="pdf"', html)
        self.assertIn("data-preview-modal", html)
        self.assertIn("cannot be replaced", html)
        self.assertNotIn('name="file"', html)


class PreviewTests(VendorDocTestCase):
    def test_view_without_downloading_every_type(self):
        pdf, png, txt, word = (self.doc(), self.doc("photo.png", PNG, "Photo"), self.doc("notes.txt", b"plain notes", "Notes"),
                               self.doc("terms.docx", docx(), "Terms"))
        self.client.login(username="doc.vm", password=PW)
        image = self.client.get(reverse("vendors:document_preview", args=[png.pk]))
        self.assertEqual(image["Content-Type"], "image/png")
        self.assertTrue(image["Content-Disposition"].startswith("inline"))
        self.assertEqual(image["X-Content-Type-Options"], "nosniff")
        self.assertEqual(image["Cache-Control"], "private, no-store")
        self.assertIn("sandbox", image["Content-Security-Policy"])
        response = self.client.get(reverse("vendors:document_preview", args=[pdf.pk]))
        self.assertEqual(response["Content-Type"], "application/pdf")
        self.assertTrue(response["Content-Disposition"].startswith("inline"))
        self.assertEqual(b"".join(response.streaming_content), PDF)
        text = self.client.get(reverse("vendors:document_preview", args=[txt.pk]))
        self.assertEqual(text["Content-Type"], "text/plain; charset=utf-8")  # never rendered as HTML
        with override_settings(PREVIEW_LIBREOFFICE="off"):
            document = self.client.get(reverse("vendors:document_preview", args=[word.pk]))
        self.assertContains(document, "Service terms for the example vendor")
        self.assertIn("sandbox", document["Content-Security-Policy"])

    def test_preview_and_download_are_audited(self):
        doc = self.doc()
        self.client.login(username="doc.auditor", password=PW)
        self.client.get(reverse("vendors:document_preview", args=[doc.pk]))
        self.client.get(reverse("vendors:document_download", args=[doc.pk]))
        entries = AuditLog.objects.filter(action=AuditAction.DOWNLOAD, object_id=str(doc.pk), actor=self.auditor).order_by("id")
        self.assertEqual([e.changes.get("mode") for e in entries], [[None, "preview"], None])
        self.assertEqual(entries[0].changes["file"], [None, "agreement.pdf"])

    def test_access_rules_match_the_download(self):
        doc = self.doc()
        url = reverse("vendors:document_preview", args=[doc.pk])
        response = self.client.get(url)
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response["Location"])
        for user, status in [("doc.manager", 403), ("doc.requester", 403), ("doc.vm", 200), ("doc.auditor", 200)]:
            self.client.login(username=user, password=PW)
            self.assertEqual(self.client.get(url).status_code, status, user)
            self.client.logout()
        self.assertFalse(AuditLog.objects.filter(action=AuditAction.DOWNLOAD, actor=self.manager).exists())

    def test_confidential_documents_are_hidden_without_the_permission(self):
        secret = self.doc(title="Bank details", is_confidential=True)
        custom = Group.objects.create(name="Document readers")
        custom.permissions.add(*Group.objects.get(name="Vendor Manager").permissions.filter(codename__in=["view_vendor", "view_vendordocument"]))
        reader = get_user_model().objects.create_user("doc.reader", "doc.reader@example.test", PW)
        reader.groups.add(custom)
        self.client.login(username="doc.reader", password=PW)
        for name in ("vendors:document_preview", "vendors:document_download"):
            self.assertEqual(self.client.get(reverse(name, args=[secret.pk])).status_code, 404, name)
        self.client.login(username="doc.vm", password=PW)
        self.assertEqual(self.client.get(reverse("vendors:document_preview", args=[secret.pk])).status_code, 200)

    def test_archived_document_can_still_be_viewed_like_downloaded(self):
        doc = self.doc(is_active=False)
        self.client.login(username="doc.vm", password=PW)
        self.assertEqual(self.client.get(reverse("vendors:document_preview", args=[doc.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("vendors:document_download", args=[doc.pk])).status_code, 200)

    def test_missing_file_is_404_and_not_audited(self):
        doc = self.doc()
        Path(doc.file.path).unlink()
        self.client.login(username="doc.vm", password=PW)
        self.assertEqual(self.client.get(reverse("vendors:document_preview", args=[doc.pk])).status_code, 404)
        self.assertFalse(AuditLog.objects.filter(action=AuditAction.DOWNLOAD, object_id=str(doc.pk)).exists())

    def test_preview_is_get_only_and_read_only(self):
        doc = self.doc()
        self.client.login(username="doc.vm", password=PW)
        before = VendorDocument.objects.values_list("title", "is_active", "updated_at").get()
        self.client.get(reverse("vendors:document_preview", args=[doc.pk]))
        self.assertEqual(VendorDocument.objects.values_list("title", "is_active", "updated_at").get(), before)


class PageTests(VendorDocTestCase):
    def test_vendor_page_offers_view_and_download(self):
        doc = self.doc("photo.png", PNG, "Site photo")
        self.client.login(username="doc.vm", password=PW)
        html = self.client.get(reverse("vendors:vendor_detail", args=[self.vendor.pk])).content.decode()
        self.assertIn(reverse("vendors:document_preview", args=[doc.pk]), html)
        self.assertIn('data-preview="image"', html)
        self.assertIn('aria-label="View Site photo"', html)
        self.assertIn('aria-label="Download Site photo"', html)
        self.assertIn('class="fw-medium tv-doc-title"', html)  # the title opens the preview too
        self.assertIn("data-preview-modal", html)
        self.assertIn("js/attachments.js", html)

    def test_contract_page_offers_view_and_download(self):
        doc = self.doc(contract=self.contract)
        self.client.login(username="doc.auditor", password=PW)
        html = self.client.get(reverse("vendors:contract_detail", args=[self.contract.pk])).content.decode()
        self.assertIn(reverse("vendors:document_preview", args=[doc.pk]), html)
        self.assertIn('data-preview="pdf"', html)
        self.assertIn("data-preview-modal", html)

    def test_no_documents_no_preview_code(self):
        self.client.login(username="doc.vm", password=PW)
        html = self.client.get(reverse("vendors:vendor_detail", args=[self.vendor.pk])).content.decode()
        self.assertNotIn("data-preview-modal", html)
        self.assertNotIn("js/attachments.js", html)

    def test_view_button_is_a_touch_target(self):
        css = (ROOT / "static/css/app.css").read_text(encoding="utf-8")
        coarse = css[css.rindex("@media (pointer: coarse)"):]
        self.assertIn("a.tv-doc-title", coarse)
