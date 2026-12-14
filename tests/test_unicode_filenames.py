"""File names in Bangla (and other scripts with combining marks) stay intact everywhere.

Bug fixed: the file-name cleaner kept letters only (Python's \\w), so Bangla vowel signs, anusvara and hasanta -
combining marks, Unicode category M - were replaced by "_" ("বাংলা রিপোর্ট.pdf" became "ব__ল_ র_প_র_ট.pdf").
"""
import shutil
import tempfile
import unicodedata
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.audit_logs.models import AuditLog
from apps.common.uploads import sanitize_filename, validate_upload
from apps.tickets import services
from apps.tickets.models import Category, Ticket, TicketAttachment
from apps.vendors.models import Vendor, VendorDocument

User = get_user_model()
PW = "Str0ng-Test-Pass!"
PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"
BANGLA = "বাংলা রিপোর্ট (জানুয়ারি ২০২৬).pdf"


class SanitizeTests(TestCase):
    def test_bangla_names_kept_exactly(self):
        for name in ("বাংলা রিপোর্ট.pdf", "মিটার-রিডিং (জানুয়ারি).xlsx", "ক্ষতিপূরণ.docx", "বিল_২০২৬.csv",
                     "র‍্যাব.txt", BANGLA):
            self.assertEqual(sanitize_filename(name), name)

    def test_other_scripts_with_marks(self):
        for name in ("हिन्दी रिपोर्ट.pdf", "العربية.txt", "Résumé.docx", "日本語.png"):
            self.assertEqual(sanitize_filename(name), name)

    def test_decomposed_names_are_normalised(self):
        decomposed = unicodedata.normalize("NFD", "Résumé.docx")
        self.assertEqual(sanitize_filename(decomposed), "Résumé.docx")

    def test_unsafe_characters_still_replaced(self):
        self.assertEqual(sanitize_filename("..\\..\\রিপোর্ট<1>.pdf"), "রিপোর্ট_1_.pdf")
        self.assertEqual(sanitize_filename("bill‮gpj.exe.pdf"), "bill_gpj.exe.pdf")  # no right-to-left trick
        self.assertEqual(sanitize_filename("a\x00b.pdf"), "a_b.pdf")
        self.assertEqual(sanitize_filename("রিপোর্ট.পিডিএফ"), "রিপোর্ট.")  # extensions are ASCII only

    def test_long_bangla_name_is_cut_safely(self):
        name = "ক" * 200 + ".pdf"
        cleaned = sanitize_filename(name)
        self.assertEqual(len(cleaned), 150)
        self.assertTrue(cleaned.endswith(".pdf"))


class BanglaAttachmentFlowTests(TestCase):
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
        self.req = User.objects.create_user("req", email="req@example.test", password=PW)
        self.req.groups.add(Group.objects.get(name="Requester"))
        self.client.login(username="req", password=PW)
        self.category = Category.objects.filter(parent__isnull=True).first()

    def test_upload_page_download_preview_and_audit_keep_the_name(self):
        r = self.client.post(reverse("tickets:ticket_create"), {
            "title": "বিলিং সমস্যা", "description": "বিস্তারিত", "category": self.category.pk, "subcategory": "",
            "new_category": "", "new_subcategory": "", "file": [SimpleUploadedFile(BANGLA, PDF)]})
        ticket = Ticket.objects.get()
        self.assertRedirects(r, reverse("tickets:ticket_detail", args=[ticket.pk]))
        attachment = TicketAttachment.objects.get()
        self.assertEqual(attachment.original_name, BANGLA)
        page = self.client.get(reverse("tickets:ticket_detail", args=[ticket.pk]))
        self.assertContains(page, BANGLA)
        expected = f"filename*=utf-8''{quote(BANGLA)}"  # RFC 6266: browsers save the file under its Bangla name
        download = self.client.get(reverse("tickets:attachment_download", args=[attachment.pk]))
        self.assertIn(expected, download["Content-Disposition"])
        self.assertTrue(download["Content-Disposition"].startswith("attachment"))
        preview = self.client.get(reverse("tickets:attachment_preview", args=[attachment.pk]))
        self.assertIn(expected, preview["Content-Disposition"])
        audit = AuditLog.objects.get(action="create", object_id=str(ticket.pk), content_type__model="ticket")
        self.assertEqual(audit.changes["attachment"], [None, BANGLA])

    def test_comment_attachment(self):
        ticket = services.create_ticket(actor=self.req, requester=self.req, title="T", description="D",
                                        category=self.category)
        f = SimpleUploadedFile("লগ ফাইল.txt", "ত্রুটি".encode())
        services.add_comment(ticket=ticket, author=self.req, body="দেখুন", uploads=[(f, validate_upload(f))])
        self.assertEqual(TicketAttachment.objects.get().original_name, "লগ ফাইল.txt")

    def test_vendor_document_keeps_bangla_name(self):
        root = User.objects.create_superuser("root", "root@example.test", PW)
        self.client.force_login(root)
        vendor = Vendor.objects.create(name="Acme", status="active")
        self.client.post(reverse("vendors:document_create", args=[vendor.pk]), {
            "title": "চুক্তি", "doc_type": VendorDocument.DocType.OTHER, "contract": "", "description": "",
            "file": SimpleUploadedFile("চুক্তিপত্র ২০২৬.pdf", PDF)})
        doc = VendorDocument.objects.get()
        self.assertEqual(doc.original_name, "চুক্তিপত্র ২০২৬.pdf")
        r = self.client.get(reverse("vendors:document_download", args=[doc.pk]))
        self.assertIn(f"filename*=utf-8''{quote('চুক্তিপত্র ২০২৬.pdf')}", r["Content-Disposition"])
