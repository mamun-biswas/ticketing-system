"""Knowledge-article attachments (Dec 2026).

Everyone who may write or edit an article (System Administrator, Ticket Manager, Support Staff on their own draft or
in-review article, vendor users on their own draft) can attach documents and pictures - when writing the article and later
when editing it - with the same file rules as ticket attachments. Everyone who can read the article can view the files in
the page (preview) or download them; people who cannot read the article get 404. Removing a file hides it (kept in the
records). Every preview and download is audited.
"""
import io
import shutil
import tempfile
import zipfile

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.audit_logs.models import AuditAction, AuditLog
from apps.knowledge_base import services
from apps.knowledge_base.models import KBArticle, KBAttachment, KBCategory
from apps.vendors.models import Vendor

PW = "Str0ng-Test-Pass!"
PNG = (b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
       b"\x00\x00\x00\rIDATx\x9cc\xf8\x0f\x00\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82")
PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"
DOCX_PARTS = {
    "[Content_Types].xml": '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                           '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                           '<Default Extension="xml" ContentType="application/xml"/>'
                           '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
    "_rels/.rels": '<?xml version="1.0"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                   '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>',
    "word/document.xml": '<?xml version="1.0"?><w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
                         '<w:p><w:r><w:t>Reset steps for the meter app</w:t></w:r></w:p></w:body></w:document>',
}


def docx():
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, text in DOCX_PARTS.items():
            z.writestr(name, text)
    return buf.getvalue()


def upload(name="guide.pdf", data=PDF, content_type="application/pdf"):
    return SimpleUploadedFile(name, data, content_type=content_type)


def make_user(username, role, **kw):
    user = get_user_model().objects.create_user(username, f"{username}@example.test", PW, **kw)
    user.groups.add(Group.objects.get(name=role))
    return user


class KBAttachmentTestCase(TestCase):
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

    @classmethod
    def setUpTestData(cls):
        cls.admin = make_user("kb.admin", "System Administrator")
        cls.manager = make_user("kb.manager", "Ticket Manager")
        cls.support = make_user("kb.support", "Support Staff")
        cls.support2 = make_user("kb.support2", "Support Staff")
        cls.requester = make_user("kb.requester", "Requester")
        cls.auditor = make_user("kb.auditor", "Auditor")
        cls.vendor = Vendor.objects.create(name="Example Vendor Ltd", status="active")
        cls.vendor_user = make_user("kb.vendor", "Vendor User", vendor=cls.vendor)
        cls.category = KBCategory.objects.create(name="Example category")

    def article(self, author=None, audience=KBArticle.Audience.EVERYONE, publish=True, **kw):
        article = services.create_article(actor=author or self.manager, title=kw.pop("title", "How to reset the meter app"),
                                          article_type="howto", category=self.category, summary="Short answer.",
                                          body="Step one.", audience=audience, **kw)
        if publish:
            services.change_status(article=article, actor=self.manager, new_status=KBArticle.Status.PUBLISHED)
        return article

    def form_data(self, **extra):
        data = {"title": "Printer jams on tray 2", "article_type": "howto", "category": self.category.pk,
                "summary": "Clear the tray.", "body": "Open the tray.", "tags": "", "audience": "everyone", "review_by": ""}
        data.update(extra)
        return data

    def attach(self, article, *files, actor=None):
        from apps.common.uploads import validate_upload
        uploads = [(f, validate_upload(f, max_size=25 * 1024 * 1024)) for f in files]
        return services.add_attachments(article=article, actor=actor or self.manager, uploads=uploads)


class UploadTests(KBAttachmentTestCase):
    def test_attach_when_writing_an_article(self):
        self.client.login(username="kb.support", password=PW)
        response = self.client.post(reverse("kb:article_create"), self.form_data(
            file=[upload(), upload("screen.png", PNG, "image/png")]))
        article = KBArticle.objects.get(title="Printer jams on tray 2")
        self.assertRedirects(response, reverse("kb:article_detail", args=[article.pk]))
        names = list(article.attachments.values_list("original_name", flat=True))
        self.assertEqual(names, ["guide.pdf", "screen.png"])
        first = article.attachments.first()
        self.assertTrue(first.file.name.startswith(f"kb_attachments/{article.pk}/"))
        self.assertNotIn("guide", first.file.name)  # stored under a random name
        self.assertEqual(first.uploaded_by, self.support)
        entry = AuditLog.objects.filter(action=AuditAction.CREATE, object_id=str(article.pk)).latest("id")
        self.assertEqual(entry.changes["attachments"], [None, "guide.pdf, screen.png"])

    def test_attach_more_when_editing(self):
        article = self.article(author=self.support, publish=False)
        self.client.login(username="kb.support", password=PW)
        response = self.client.post(reverse("kb:article_edit", args=[article.pk]), self.form_data(
            title=article.title, summary=article.summary, body=article.body, file=[upload("steps.docx", docx(),
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document")]), follow=True)
        self.assertContains(response, "1 file attached.")
        self.assertEqual(article.attachments.get().original_name, "steps.docx")
        article.refresh_from_db()
        self.assertEqual(article.version, 1)  # files do not create a text revision

    def test_text_and_files_together(self):
        article = self.article(author=self.support, publish=False)
        self.client.login(username="kb.support", password=PW)
        response = self.client.post(reverse("kb:article_edit", args=[article.pk]), self.form_data(
            title="New title", summary=article.summary, body=article.body, file=[upload()]), follow=True)
        self.assertContains(response, "Article updated. 1 file attached.")

    def test_forms_offer_the_picker(self):
        self.client.login(username="kb.support", password=PW)
        html = self.client.get(reverse("kb:article_create")).content.decode()
        self.assertIn('enctype="multipart/form-data"', html)
        self.assertIn("data-attach", html)
        self.assertIn("data-dropzone", html)
        self.assertIn("js/attachments.js", html)

    def test_file_rules_are_the_ticket_rules(self):
        self.client.login(username="kb.support", password=PW)
        response = self.client.post(reverse("kb:article_create"), self.form_data(
            file=[upload("page.html", b"<html><script>alert(1)</script></html>", "text/html")]))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(KBArticle.objects.filter(title="Printer jams on tray 2").exists())
        self.assertContains(response, "page.html")
        response = self.client.post(reverse("kb:article_create"), self.form_data(
            file=[upload("fake.pdf", b"MZ\x90\x00 not a pdf", "application/pdf")]))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(KBAttachment.objects.exists())

    @override_settings(KB_ATTACHMENT_MAX_BYTES=10)
    def test_size_limit(self):
        self.client.login(username="kb.support", password=PW)
        response = self.client.post(reverse("kb:article_create"), self.form_data(file=[upload()]))
        self.assertEqual(response.status_code, 200)
        self.assertFalse(KBAttachment.objects.exists())

    @override_settings(KB_ATTACHMENT_MAX_FILES=1)
    def test_files_per_save(self):
        self.client.login(username="kb.support", password=PW)
        response = self.client.post(reverse("kb:article_create"), self.form_data(file=[upload(), upload("b.pdf")]))
        self.assertContains(response, "Attach at most 1 files at a time.")

    @override_settings(KB_ATTACHMENT_MAX_PER_ARTICLE=2)
    def test_files_per_article_and_nothing_half_saved(self):
        article = self.article(author=self.support, publish=False)
        self.attach(article, upload(), upload("b.pdf"), actor=self.support)
        self.client.login(username="kb.support", password=PW)
        response = self.client.post(reverse("kb:article_edit", args=[article.pk]), self.form_data(
            title="Changed title", summary=article.summary, body=article.body, file=[upload("c.pdf")]))
        self.assertContains(response, "at most 2 attached files")
        article.refresh_from_db()
        self.assertEqual(article.title, "How to reset the meter app")  # the text change was rolled back too
        self.assertEqual(article.attachments.count(), 2)

    def test_who_may_attach(self):
        published = self.article(author=self.support)  # support staff cannot edit a published article
        for user in (self.requester, self.auditor, self.support):
            with self.subTest(user=user.username):
                self.client.force_login(user)
                self.assertIn(self.client.get(reverse("kb:article_edit", args=[published.pk])).status_code, (403, 404))
        with self.assertRaises(Exception):
            self.attach(published, upload(), actor=self.support2)
        self.attach(published, upload(), actor=self.manager)  # editors may
        self.assertEqual(published.attachments.count(), 1)

    def test_vendor_user_on_own_draft_only(self):
        self.client.login(username="kb.vendor", password=PW)
        self.client.post(reverse("kb:article_create"), self.form_data(title="Vendor how-to", file=[upload()]))
        article = KBArticle.objects.get(title="Vendor how-to")
        self.assertEqual(article.attachments.count(), 1)
        services.change_status(article=article, actor=self.vendor_user, new_status=KBArticle.Status.REVIEW)
        self.assertEqual(self.client.get(reverse("kb:article_edit", args=[article.pk])).status_code, 403)


class ViewAndDownloadTests(KBAttachmentTestCase):
    def setUp(self):
        self.public = self.article(title="Public article")
        self.attach(self.public, upload("screen.png", PNG, "image/png"), upload(),
                    upload("steps.docx", docx(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
                    upload("notes.txt", b"plain <b>text</b>", "text/plain"))
        self.png, self.pdf, self.docx, self.txt = self.public.attachments.order_by("id")

    def test_article_page_lists_files_with_preview_and_download(self):
        self.client.login(username="kb.requester", password=PW)
        html = self.client.get(reverse("kb:article_detail", args=[self.public.pk])).content.decode()
        self.assertIn('id="filesTitle"', html)
        for a in (self.png, self.pdf, self.docx, self.txt):
            self.assertIn(reverse("kb:attachment_preview", args=[a.pk]), html)
            self.assertIn(reverse("kb:attachment_download", args=[a.pk]), html)
        self.assertIn('data-preview="image"', html)
        self.assertIn("data-preview-modal", html)
        self.assertIn("js/attachments.js", html)
        self.assertNotIn(reverse("kb:attachment_remove", args=[self.png.pk]), html)  # readers cannot remove

    def test_view_without_downloading(self):
        self.client.login(username="kb.requester", password=PW)
        image = self.client.get(reverse("kb:attachment_preview", args=[self.png.pk]))
        self.assertEqual(image["Content-Type"], "image/png")
        self.assertTrue(image["Content-Disposition"].startswith("inline"))
        self.assertEqual(image["X-Content-Type-Options"], "nosniff")
        self.assertIn("sandbox", image["Content-Security-Policy"])
        pdf = self.client.get(reverse("kb:attachment_preview", args=[self.pdf.pk]))
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertTrue(pdf["Content-Disposition"].startswith("inline"))
        text = self.client.get(reverse("kb:attachment_preview", args=[self.txt.pk]))
        self.assertEqual(text["Content-Type"], "text/plain; charset=utf-8")  # never rendered as HTML
        with override_settings(PREVIEW_LIBREOFFICE="off"):
            document = self.client.get(reverse("kb:attachment_preview", args=[self.docx.pk]))
        self.assertContains(document, "Reset steps for the meter app")
        self.assertIn("sandbox", document["Content-Security-Policy"])

    def test_download(self):
        self.client.login(username="kb.requester", password=PW)
        response = self.client.get(reverse("kb:attachment_download", args=[self.pdf.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Disposition"].startswith("attachment"))
        self.assertIn("guide.pdf", response["Content-Disposition"])
        self.assertEqual(response["X-Content-Type-Options"], "nosniff")
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(b"".join(response.streaming_content), PDF)

    def test_preview_and_download_are_audited(self):
        self.client.login(username="kb.requester", password=PW)
        self.client.get(reverse("kb:attachment_preview", args=[self.png.pk]))
        self.client.get(reverse("kb:attachment_download", args=[self.png.pk]))
        entries = AuditLog.objects.filter(action=AuditAction.DOWNLOAD, object_id=str(self.public.pk), actor=self.requester).order_by("id")
        self.assertEqual([e.changes.get("mode") for e in entries], [[None, "preview"], None])
        self.assertEqual(entries[1].changes["file"], [None, "screen.png"])

    def test_hidden_articles_hide_their_files(self):
        staff_only = self.article(title="Staff article", audience=KBArticle.Audience.STAFF)
        draft = self.article(title="Draft article", author=self.support, publish=False)
        self.attach(staff_only, upload())
        self.attach(draft, upload(), actor=self.support)
        staff_file, draft_file = staff_only.attachments.get(), draft.attachments.get()
        cases = [(self.requester, staff_file, 404), (self.vendor_user, staff_file, 404), (self.support, staff_file, 200),
                 (self.support2, draft_file, 404), (self.requester, draft_file, 404), (self.support, draft_file, 200),
                 (self.auditor, draft_file, 200)]
        for user, attachment, status in cases:
            for name in ("kb:attachment_preview", "kb:attachment_download"):
                with self.subTest(user=user.username, file=attachment.article.title, view=name):
                    self.client.force_login(user)
                    self.assertEqual(self.client.get(reverse(name, args=[attachment.pk])).status_code, status)

    def test_sign_in_required(self):
        response = self.client.get(reverse("kb:attachment_download", args=[self.pdf.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("accounts:login"), response["Location"])

    def test_missing_file_is_404(self):
        self.pdf.file.delete(save=False)
        self.client.login(username="kb.requester", password=PW)
        self.assertEqual(self.client.get(reverse("kb:attachment_download", args=[self.pdf.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("kb:attachment_preview", args=[self.pdf.pk])).status_code, 404)

    def test_list_shows_a_paperclip_count(self):
        self.client.login(username="kb.requester", password=PW)
        html = self.client.get(reverse("kb:article_list")).content.decode()
        self.assertIn('title="4 attached files"', html)


class RemoveTests(KBAttachmentTestCase):
    def setUp(self):
        self.public = self.article(title="Public article")
        self.attach(self.public, upload(), upload("b.pdf"))
        self.first, self.second = self.public.attachments.order_by("id")

    def test_editor_removes_from_the_edit_page(self):
        self.client.login(username="kb.manager", password=PW)
        edit_url = reverse("kb:article_edit", args=[self.public.pk])
        html = self.client.get(edit_url).content.decode()
        self.assertIn(reverse("kb:attachment_remove", args=[self.first.pk]), html)
        self.assertIn('data-confirm-tone="danger"', html)
        self.assertIn("2 of 20", html)
        response = self.client.post(reverse("kb:attachment_remove", args=[self.first.pk]), {"next": edit_url})
        self.assertRedirects(response, edit_url)
        self.first.refresh_from_db()
        self.assertFalse(self.first.is_active)
        self.assertEqual(self.first.removed_by, self.manager)
        self.assertTrue(self.first.file.storage.exists(self.first.file.name))  # kept in the records
        entry = AuditLog.objects.filter(action=AuditAction.UPDATE, object_id=str(self.public.pk)).latest("id")
        self.assertEqual(entry.changes["attachments"], ["guide.pdf", None])
        # gone from the article for everyone
        self.client.login(username="kb.requester", password=PW)
        self.assertEqual(self.client.get(reverse("kb:attachment_download", args=[self.first.pk])).status_code, 404)
        self.assertNotContains(self.client.get(reverse("kb:article_detail", args=[self.public.pk])),
                               reverse("kb:attachment_preview", args=[self.first.pk]))

    def test_remove_needs_post_and_edit_rights(self):
        self.client.login(username="kb.manager", password=PW)
        self.assertEqual(self.client.get(reverse("kb:attachment_remove", args=[self.first.pk])).status_code, 405)
        self.client.login(username="kb.requester", password=PW)
        self.assertEqual(self.client.post(reverse("kb:attachment_remove", args=[self.first.pk])).status_code, 403)
        self.first.refresh_from_db()
        self.assertTrue(self.first.is_active)

    def test_next_only_goes_back_to_the_article(self):
        self.client.login(username="kb.manager", password=PW)
        response = self.client.post(reverse("kb:attachment_remove", args=[self.second.pk]), {"next": "https://evil.example.test/"})
        self.assertRedirects(response, reverse("kb:article_detail", args=[self.public.pk]))

    def test_removed_files_free_a_place(self):
        with override_settings(KB_ATTACHMENT_MAX_PER_ARTICLE=2):
            with self.assertRaises(Exception):
                self.attach(self.public, upload("c.pdf"))
            services.remove_attachment(attachment=self.first, actor=self.manager)
            self.attach(self.public, upload("c.pdf"))
        self.assertEqual(self.public.attachments.filter(is_active=True).count(), 2)


class TicketAttachmentsUnchangedTests(TestCase):
    """The shared helpers serve ticket attachments exactly as before."""

    def test_ticket_views_use_the_shared_helpers(self):
        from apps.tickets import views
        self.assertEqual(views.file_views.preview_response.__module__, "apps.common.file_views")
        from apps.tickets.forms import AttachmentsMixin
        self.assertEqual(AttachmentsMixin.attach_max_bytes_setting, "TICKET_ATTACHMENT_MAX_BYTES")


class SharedScriptAndStyleTests(TestCase):
    """Found in the browser check (Dec 2026); the same code serves ticket attachments."""

    def test_focus_returns_to_the_link_that_opened_the_preview(self):
        from pathlib import Path

        from django.conf import settings
        js = (Path(settings.BASE_DIR) / "static/js/attachments.js").read_text(encoding="utf-8")
        self.assertIn("opener = link;", js)
        self.assertIn("if (opener && document.contains(opener)) { opener.focus(); }", js)
        tickets = (Path(settings.BASE_DIR) / "static/js/tickets.js").read_text(encoding="utf-8")
        self.assertNotIn("data-preview-modal", tickets)  # one copy of the preview code

    def test_file_buttons_never_shrink(self):
        from pathlib import Path

        from django.conf import settings
        css = (Path(settings.BASE_DIR) / "static/css/app.css").read_text(encoding="utf-8")
        self.assertIn(".tv-file-act, .tv-file > form { flex-shrink: 0; }", css)


class NoEmptyHintTests(KBAttachmentTestCase):
    def test_article_without_files_shows_no_attachment_block(self):
        # the editor's "No attachments - Edit the article" hint was a small inline link on touch screens (crawl); the
        # page header's Edit button already leads to the attachment picker
        article = self.article(title="Plain article")
        self.client.login(username="kb.manager", password=PW)
        html = self.client.get(reverse("kb:article_detail", args=[article.pk])).content.decode()
        self.assertNotIn("tv-article-files", html)
        self.assertNotIn("data-preview-modal", html)
        self.assertIn(reverse("kb:article_edit", args=[article.pk]), html)
