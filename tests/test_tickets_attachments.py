"""Ticket attachments: 25 MB per file, several files per ticket/comment (incl. pasted screenshots), and preview.

Pasting itself happens in the browser (static/js/tickets.js turns a clipboard image into a normal file of the
file input, named screenshot-<date>-<time>.png); on the server it is an ordinary PNG upload, tested here as such.
"""
import shutil
import tempfile

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.audit_logs.models import AuditLog
from apps.common.uploads import preview_kind, validate_upload
from apps.tickets import services
from apps.tickets.models import Category, Ticket, TicketAttachment
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"
MB = 1024 * 1024
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 64
PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"
DOCX = b"PK\x03\x04" + b"\x00" * 64


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


def upload(name, content, content_type="application/octet-stream"):
    return SimpleUploadedFile(name, content, content_type=content_type)


class AttachmentTestCase(TestCase):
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
        self.sup = make_user("sup", "Support Staff")
        self.other = make_user("other", "Requester")
        self.category = Category.objects.filter(parent__isnull=True).first()

    def create(self, files, user=None):
        self.client.login(username=(user or self.req).username, password=PW)
        return self.client.post(reverse("tickets:ticket_create"), {
            "title": "Screen freezes", "description": "See screenshots", "category": self.category.pk,
            "subcategory": "", "new_category": "", "new_subcategory": "", "file": files})


class LimitTests(AttachmentTestCase):
    def test_default_limit_is_25_mb_and_10_files(self):
        self.assertEqual(settings.TICKET_ATTACHMENT_MAX_BYTES, 25 * MB)
        self.assertEqual(settings.TICKET_ATTACHMENT_MAX_FILES, 10)
        self.assertEqual(settings.VENDOR_DOCUMENT_MAX_BYTES, 25 * MB)  # vendor documents: 25 MB too since 14 Dec 2026

    def test_file_over_10_mb_is_now_accepted(self):
        r = self.create([upload("big.pdf", PDF + b"0" * (12 * MB))])
        ticket = Ticket.objects.get()
        self.assertRedirects(r, reverse("tickets:ticket_detail", args=[ticket.pk]))
        self.assertEqual(ticket.attachments.get().size, len(PDF) + 12 * MB)

    @override_settings(TICKET_ATTACHMENT_MAX_BYTES=1 * MB)
    def test_file_over_the_limit_is_refused_with_its_name(self):
        r = self.create([upload("small.png", PNG), upload("huge.pdf", PDF + b"0" * (2 * MB))])
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "huge.pdf: The file is too large (maximum 1 MB per file).")
        self.assertFalse(Ticket.objects.exists())  # nothing saved when one file fails
        self.assertFalse(TicketAttachment.objects.exists())

    def test_exactly_25_mb_accepted_and_one_byte_more_refused(self):
        ok = self.create([upload("edge.txt", b"a" * (25 * MB))])
        self.assertEqual(ok.status_code, 302)
        bad = self.create([upload("over.txt", b"a" * (25 * MB + 1))])
        self.assertContains(bad, "over.txt: The file is too large (maximum 25 MB per file).")

    @override_settings(TICKET_ATTACHMENT_MAX_FILES=2)
    def test_too_many_files(self):
        r = self.create([upload(f"s{i}.png", PNG) for i in range(3)])
        self.assertContains(r, "Attach at most 2 files at a time.")
        self.assertFalse(Ticket.objects.exists())

    def test_form_shows_new_limits_and_paste_hint(self):
        self.client.login(username="req", password=PW)
        page = self.client.get(reverse("tickets:ticket_create"))
        self.assertContains(page, "up to 10 files, 25 MB each")
        self.assertContains(page, "paste a screenshot (Ctrl+V)")
        html = str(page.context["form"]["file"])
        self.assertIn("multiple", html)
        self.assertIn(f'data-max-bytes="{25 * MB}"', html)
        self.assertIn("data-attach", html)


class MultipleFileTests(AttachmentTestCase):
    def test_ticket_with_several_files_incl_pasted_screenshot(self):
        files = [upload("screenshot-20261201-101530.png", PNG, "image/png"), upload("photo.jpg", JPG, "image/jpeg"),
                 upload("report.docx", DOCX)]
        self.create(files)
        ticket = Ticket.objects.get()
        names = list(ticket.attachments.values_list("original_name", flat=True))
        self.assertEqual(names, ["screenshot-20261201-101530.png", "photo.jpg", "report.docx"])
        self.assertTrue(all(a.comment_id is None for a in ticket.attachments.all()))
        audit = AuditLog.objects.get(action="create", object_id=str(ticket.pk), content_type__model="ticket")
        self.assertEqual(audit.changes["attachment"], [None, "screenshot-20261201-101530.png, photo.jpg, report.docx"])

    def test_single_file_still_works_and_bad_type_refused(self):
        self.create(upload("only.pdf", PDF))
        self.assertEqual(Ticket.objects.get().attachments.count(), 1)
        r = self.create([upload("evil.html", b"<script>")])
        self.assertContains(r, "evil.html: File type")

    def test_fake_image_refused(self):
        r = self.create([upload("screenshot.png", b"not really a png")])
        self.assertContains(r, "screenshot.png: The file content does not match its extension.")

    def test_comment_with_several_files(self):
        ticket = services.create_ticket(actor=self.req, requester=self.req, title="T", description="D",
                                        category=self.category)
        self.client.login(username="sup", password=PW)
        self.client.post(reverse("tickets:ticket_comment", args=[ticket.pk]),
                         {"body": "Logs attached", "file": [upload("a.txt", b"log 1"), upload("b.png", PNG)]})
        comment = ticket.comments.get()
        self.assertEqual(list(comment.attachments.values_list("original_name", flat=True)), ["a.txt", "b.png"])
        page = self.client.get(reverse("tickets:ticket_detail", args=[ticket.pk]))
        self.assertContains(page, "Paste a screenshot here (Ctrl+V)")
        self.assertContains(page, reverse("tickets:attachment_preview", args=[comment.attachments.first().pk]))

    def test_requester_without_attachment_permission_has_no_field(self):
        group = Group.objects.get(name="Requester")
        group.permissions.remove(*group.permissions.filter(codename="add_ticketattachment"))
        self.client.login(username="req", password=PW)
        self.assertNotIn("file", self.client.get(reverse("tickets:ticket_create")).context["form"].fields)


class PreviewTests(AttachmentTestCase):
    def setUp(self):
        super().setUp()
        self.ticket = services.create_ticket(actor=self.req, requester=self.req, title="T", description="D",
                                             category=self.category)
        self.files = {}
        for name, data in (("shot.png", PNG), ("doc.pdf", PDF), ("log.txt", "লগ ফাইল\nline".encode()),
                           ("data.csv", b"a,b\n1,2"), ("report.docx", DOCX)):
            f = upload(name, data)
            self.files[name] = services._store_attachment(ticket=self.ticket, comment=None, upload=f,
                                                          info=validate_upload(f), actor=self.req)

    def url(self, name):
        return reverse("tickets:attachment_preview", args=[self.files[name].pk])

    def get(self, name, user=None):
        self.client.login(username=(user or self.req).username, password=PW)
        return self.client.get(self.url(name))

    def test_preview_kinds(self):
        # every allowed type has a preview; Office and CSV are converted on the server ("document")
        self.assertEqual([preview_kind(n) for n in ("a.PNG", "b.jpeg", "c.pdf", "d.txt", "e.csv", "f.docx", "g.xls", "h")],
                         ["image", "image", "pdf", "text", "document", "document", "document", ""])

    def test_image_shown_inline_with_safe_headers(self):
        r = self.get("shot.png")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "image/png")
        self.assertTrue(r["Content-Disposition"].startswith("inline"))
        self.assertEqual(r["X-Content-Type-Options"], "nosniff")
        self.assertIn("sandbox", r["Content-Security-Policy"])
        self.assertEqual(r["X-Frame-Options"], "DENY")  # the dialog fetches the file; nobody may frame it
        self.assertEqual(b"".join(r.streaming_content), PNG)

    def test_pdf_and_text(self):
        r = self.get("doc.pdf")
        self.assertEqual((r["Content-Type"], r["Content-Disposition"][:6]), ("application/pdf", "inline"))
        self.assertNotIn("Content-Security-Policy", r)
        r = self.get("log.txt")  # text always as plain text, never as HTML
        self.assertEqual(r["Content-Type"], "text/plain; charset=utf-8")
        self.assertIn("sandbox", r["Content-Security-Policy"])
        r = self.get("data.csv")  # CSV: a table generated by us, sandboxed
        self.assertEqual(r["Content-Type"], "text/html; charset=utf-8")
        self.assertIn("sandbox", r["Content-Security-Policy"])
        self.assertContains(r, "<td>1</td><td>2</td>", html=False)

    @override_settings(PREVIEW_LIBREOFFICE="off")
    def test_every_attachment_has_a_preview(self):
        r = self.get("report.docx")  # a damaged .docx: a clear message instead of an error
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "This file cannot be previewed")
        self.client.login(username="req", password=PW)
        page = self.client.get(reverse("tickets:ticket_detail", args=[self.ticket.pk])).content.decode()
        self.assertIn(self.url("report.docx"), page)
        self.assertIn('data-preview="document"', page)
        self.assertIn(self.url("shot.png"), page)
        self.assertIn('data-preview="image"', page)
        self.assertIn('data-preview="pdf"', page)
        self.assertIn("attachmentPreview", page)  # the dialog

    def test_preview_is_audited(self):
        self.get("shot.png")
        entry = AuditLog.objects.filter(action="download").latest("id")
        self.assertEqual(entry.changes, {"file": [None, "shot.png"], "mode": [None, "preview"]})

    def test_same_access_rules_as_download(self):
        self.assertEqual(self.get("shot.png", user=self.other).status_code, 404)  # not their ticket
        acme = Vendor.objects.create(name="Acme", status="active")
        vendor_user = make_user("vu", "Vendor User", vendor=acme)
        self.assertEqual(self.get("shot.png", user=vendor_user).status_code, 404)
        self.client.logout()
        self.assertEqual(self.client.get(self.url("shot.png")).status_code, 302)  # to sign-in

    def test_internal_note_files_stay_hidden(self):
        comment = services.add_comment(ticket=self.ticket, author=self.sup, body="note", is_internal=True)
        f = upload("secret.png", PNG)
        hidden = services._store_attachment(ticket=self.ticket, comment=comment, upload=f, info=validate_upload(f),
                                            actor=self.sup)
        self.client.login(username="req", password=PW)
        self.assertEqual(self.client.get(reverse("tickets:attachment_preview", args=[hidden.pk])).status_code, 404)
        self.client.login(username="sup", password=PW)
        self.assertEqual(self.client.get(reverse("tickets:attachment_preview", args=[hidden.pk])).status_code, 200)

    def test_download_still_forces_a_download(self):
        self.client.login(username="req", password=PW)
        r = self.client.get(reverse("tickets:attachment_download", args=[self.files["shot.png"].pk]))
        self.assertTrue(r["Content-Disposition"].startswith("attachment"))
