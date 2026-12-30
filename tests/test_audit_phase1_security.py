"""Production-readiness audit 16 Dec 2026, remediation phase 1 (owner approval 16 Dec 2026). Invented data only.

SEC-009: crafted/huge Office files are refused before the built-in preview (inside the server process) or LibreOffice
         unpacks them, the generated page is capped, built-in previews run a few at a time, a LibreOffice timeout is
         remembered (for the same stored file) instead of being repeated on every request.
SEC-008: people who manage users may only give roles - and only manage users - within their own permissions.
SEC-010: System status warns when the visitors' addresses would be read wrongly behind a proxy (or could be faked).
"""
import io
import os
import time
import zipfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import PermissionDenied
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.accounts import services as account_services
from apps.accounts.forms import UserUpdateForm
from apps.common import previews
from apps.operations import services as ops
from tests.test_tickets_attachment_preview import PNG, PW, PreviewCase, SAMPLE_DOCX, make_user, xlsx_bytes

User = get_user_model()
W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'


def zipped(files):
    """A compressed Office-style package; values may be bytes or str."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return buf.getvalue()


def big_docx(xml_bytes, extra=None):
    """A .docx whose word/document.xml is about `xml_bytes` long (tiny repeated paragraphs, compresses ~300:1)."""
    para = "<w:p><w:r><w:t>Invented text for a size test.</w:t></w:r></w:p>"
    body = para * max(1, xml_bytes // len(para))
    files = {
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/><Default Extension="png" ContentType="image/png"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        "_rels/.rels": '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>',
        "word/document.xml": f'<?xml version="1.0" encoding="UTF-8"?><w:document {W}><w:body>{body}</w:body></w:document>',
    }
    files.update(extra or {})
    return zipped(files)


def xlsx_package(sheet_xml, strings_xml='<si><t>x</t></si>'):
    return zipped({
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/></Types>',
        "_rels/.rels": '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<?xml version="1.0" encoding="UTF-8"?><workbook {S} xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Data" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/></Relationships>',
        "xl/sharedStrings.xml": f'<?xml version="1.0" encoding="UTF-8"?><sst {S}>{strings_xml}</sst>',
        "xl/worksheets/sheet1.xml": sheet_xml,
    })


def sheet(rows, dimension=True):
    row = '<row><c t="n"><v>7</v></c></row>'
    dim = f'<dimension ref="A1:A{rows}"/>' if dimension else ""
    return f'<?xml version="1.0" encoding="UTF-8"?><worksheet {S}>{dim}<sheetData>{row * rows}</sheetData></worksheet>'


MB = 1024 * 1024


# ====================================================================== SEC-009
@override_settings(PREVIEW_LIBREOFFICE="off")
class BuiltInPreviewLimitTests(PreviewCase):
    def setUp(self):
        super().setUp()
        previews._builtin_slots = None
        self.addCleanup(setattr, previews, "_builtin_slots", None)

    def html(self, name, data):
        response = self.preview(self.attach(name, data))
        self.assertEqual(response.status_code, 200)
        return response.content.decode()

    def test_crafted_word_file_is_refused_quickly_without_unpacking(self):
        data = big_docx(6 * MB)  # over the default 5 MB part limit; well under 1 MB on disk
        self.assertLess(len(data), MB)
        with mock.patch("mammoth.convert_to_html") as convert:
            started = time.perf_counter()
            page = self.html("crafted.docx", data)
        self.assertLess(time.perf_counter() - started, 2)
        self.assertIn("too large to preview", page)
        self.assertIn("Download", page)
        convert.assert_not_called()

    @override_settings(PREVIEW_MAX_PART_MB=1)
    def test_part_limit_is_a_setting_and_smaller_documents_still_preview(self):
        self.assertIn("too large to preview", self.html("over.docx", big_docx(int(1.2 * MB))))
        page = self.html("under.docx", big_docx(int(0.5 * MB)))
        self.assertIn("Invented text for a size test.", page)
        self.assertNotIn("too large to preview", page)

    def test_normal_files_preview_as_before(self):
        self.assertIn("Upgrade plan", self.html("plan.docx", SAMPLE_DOCX))
        self.assertIn("Faults", self.html("faults.xlsx", xlsx_bytes()))

    @override_settings(PREVIEW_MAX_UNZIPPED_MB=1)
    def test_whole_word_package_is_limited(self):
        picture = PNG + b"\x00" * (2 * MB)  # media is not an XML part, but counts for the whole package
        self.assertIn("too large to preview", self.html("photos.docx", big_docx(1000, {"word/media/a.png": picture})))

    @override_settings(PREVIEW_MAX_PART_MB=1, PREVIEW_MAX_UNZIPPED_MB=1)
    def test_large_spreadsheet_that_states_its_size_is_streamed(self):
        page = self.html("big.xlsx", xlsx_package(sheet(60_000)))  # ≈2 MB sheet: only the first rows are read
        self.assertIn(f"first {previews.MAX_ROWS} of 60000 rows", page)

    @override_settings(PREVIEW_MAX_PART_MB=1)
    def test_spreadsheet_without_size_or_with_huge_strings_is_refused(self):
        self.assertIn("too large to preview", self.html("nosize.xlsx", xlsx_package(sheet(60_000, dimension=False))))
        strings = "<si><t>Invented shared string</t></si>" * 40_000  # ≈1.4 MB, read whole by the reader
        self.assertIn("too large to preview", self.html("strings.xlsx", xlsx_package(sheet(3), strings)))
        self.assertIn("Data", self.html("small.xlsx", xlsx_package(sheet(3))))

    def test_size_tag_must_come_before_the_data(self):
        head = sheet(3).encode()
        self.assertTrue(previews._DIMENSION.search(head))
        late = f'<worksheet {S}><sheetData><row/></sheetData><dimension ref="A1"/></worksheet>'.encode()
        with zipfile.ZipFile(io.BytesIO(xlsx_package(late.decode()))) as zf:
            self.assertFalse(previews._states_size(zf, zf.getinfo("xl/worksheets/sheet1.xml")))
        with zipfile.ZipFile(io.BytesIO(xlsx_package(sheet(3)))) as zf:
            self.assertTrue(previews._states_size(zf, zf.getinfo("xl/worksheets/sheet1.xml")))

    def test_generated_page_is_capped(self):
        with mock.patch.object(previews, "MAX_HTML", 1000):
            self.assertIn("too large to preview", self.html("long.docx", big_docx(20_000)))

    def test_pictures_are_read_only_up_to_the_picture_limit(self):
        """A huge picture inside a Word file is never read whole: at most the picture limit + 1 byte, then skipped."""
        sizes = []

        class Picture(io.BytesIO):
            def read(self, size=-1):
                sizes.append(size)
                return super().read(size)

        captured = {}

        def img_element(fn):
            captured["fn"] = fn
            return fn

        with mock.patch("mammoth.images.img_element", side_effect=img_element), \
                mock.patch("mammoth.convert_to_html", return_value=mock.Mock(value="<p>Invented</p>")):
            path = Path(self.attach("picture.docx", SAMPLE_DOCX).file.path)
            previews._docx(str(path))
        picture = mock.Mock(content_type="image/png", alt_text="")
        picture.open.return_value = Picture(PNG + b"\x00" * (previews.MAX_IMAGE_BYTES * 2))
        result = captured["fn"](picture)
        self.assertEqual(sizes, [previews.MAX_IMAGE_BYTES + 1])
        self.assertEqual(result["src"], "")  # too large: skipped, as before
        self.assertEqual(result["alt"], "Image not shown in the preview")

    @override_settings(PREVIEW_QUEUE_WAIT=0)
    def test_only_a_few_built_in_previews_at_once(self):
        slots = previews.builtin_slots()
        held = 0
        while slots.acquire(blocking=False):
            held += 1
        self.assertEqual(held, settings.PREVIEW_MAX_BUILTIN)
        try:
            page = self.html("plan.docx", SAMPLE_DOCX)
        finally:
            for _ in range(held):
                slots.release()
        self.assertIn("busy creating other previews", page)
        self.assertIn("Upgrade plan", self.html("plan2.docx", SAMPLE_DOCX))  # free again

    def test_csv_and_old_excel_also_use_the_slots(self):
        with mock.patch.object(previews, "builtin_slots", wraps=previews.builtin_slots) as used:
            self.html("list.csv", b"a,b\n1,2\n")
        used.assert_called_once()


class ConversionTimeoutMemoryTests(PreviewCase):
    def setUp(self):
        super().setUp()
        previews._conversion_slots = None
        self.addCleanup(setattr, previews, "_conversion_slots", None)

    def test_timeout_is_remembered_for_the_same_stored_file(self):
        attachment = self.attach("faults.xlsx", xlsx_bytes())
        timeout = previews.subprocess.TimeoutExpired("soffice", 1)
        with mock.patch.object(previews, "libreoffice", return_value="/opt/soffice"), \
                mock.patch.object(previews.subprocess, "run", side_effect=timeout) as run:
            first = self.preview(attachment).content.decode()
            second = self.preview(attachment).content.decode()
        self.assertEqual(run.call_count, 1)  # not started again for the same file
        for page in (first, second):
            self.assertIn("Exact preview not available (The document took too long to convert)", page)
            self.assertIn("Faults", page)  # built-in preview as before

    def test_memory_ignores_other_files_and_expires(self):
        source = Path(self.attach("faults.xlsx", xlsx_bytes()).file.path)
        target = previews.cached_pdf_path("memory-test")
        target.parent.mkdir(parents=True, exist_ok=True)
        marker = previews._timeout_marker(target)
        marker.write_text("another-stored-name.xlsx", encoding="utf-8")
        self.assertFalse(previews._timed_out_recently(target, str(source)))
        marker.write_text(source.name, encoding="utf-8")
        self.assertTrue(previews._timed_out_recently(target, str(source)))
        old = time.time() - previews.TIMEOUT_MEMORY - 60
        os.utime(marker, (old, old))
        self.assertFalse(previews._timed_out_recently(target, str(source)))


class LibreOfficeLimitTests(PreviewCase):
    """The same limits apply before LibreOffice starts (its own process reached 2.5 GB on a 174 KB crafted file)."""

    def setUp(self):
        super().setUp()
        previews._conversion_slots = None
        self.addCleanup(setattr, previews, "_conversion_slots", None)

    def test_crafted_file_never_reaches_libreoffice(self):
        attachment = self.attach("crafted.docx", big_docx(6 * MB))
        with mock.patch.object(previews, "libreoffice", return_value="/opt/soffice"), \
                mock.patch.object(previews.subprocess, "run") as run, mock.patch("mammoth.convert_to_html") as convert:
            page = self.preview(attachment).content.decode()
        run.assert_not_called()
        convert.assert_not_called()
        self.assertIn("too large to preview", page)

    @override_settings(PREVIEW_MAX_PART_MB=1)
    def test_large_spreadsheet_skips_libreoffice_but_keeps_the_streamed_preview(self):
        attachment = self.attach("big.xlsx", xlsx_package(sheet(60_000)))
        with mock.patch.object(previews, "libreoffice", return_value="/opt/soffice"), \
                mock.patch.object(previews.subprocess, "run") as run:
            page = self.preview(attachment).content.decode()
        run.assert_not_called()
        self.assertIn(f"first {previews.MAX_ROWS} of 60000 rows", page)
        self.assertIn("Exact preview not available (The document is too large to preview)", page)

    def test_normal_file_still_goes_to_libreoffice(self):
        def fake(cmd, **kwargs):
            Path(cmd[cmd.index("--outdir") + 1], "source.pdf").write_bytes(b"%PDF-1.4\n%%EOF")
            return mock.Mock(returncode=0)
        attachment = self.attach("plan.docx", SAMPLE_DOCX)
        with mock.patch.object(previews, "libreoffice", return_value="/opt/soffice"), \
                mock.patch.object(previews.subprocess, "run", side_effect=fake):
            self.assertEqual(self.preview(attachment)["Content-Type"], "application/pdf")


# ====================================================================== SEC-008
class DelegatedUserAdministrationTests(TestCase):
    def setUp(self):
        accounts = Permission.objects.filter(content_type__app_label="accounts")
        self.helper_role = Group.objects.create(name="Example user helper")
        self.helper_role.permissions.set(accounts.filter(codename__in=[
            "view_user", "add_user", "change_user", "assign_user_roles", "reset_user_password", "view_department"]))
        self.small_role = Group.objects.create(name="Example directory reader")
        self.small_role.permissions.set(accounts.filter(codename__in=["view_user", "view_department"]))
        self.admin_role = Group.objects.get(name="System Administrator")
        self.helper = make_user("helper", "Example user helper")
        self.admin = make_user("boss", "System Administrator")
        self.reader = make_user("reader", "Example directory reader")
        self.plain = make_user("plain")
        self.client.login(username="helper", password=PW)

    def form_data(self, user, roles):
        return {"email": user.email, "first_name": "Invented", "last_name": "Person", "user_type": "internal",
                "is_active": "on", "roles": [r.pk for r in roles]}

    def test_only_roles_within_own_permissions_are_offered(self):
        offered = set(account_services.assignable_roles(self.helper).values_list("name", flat=True))
        self.assertIn("Example directory reader", offered)
        self.assertIn("Example user helper", offered)
        self.assertNotIn("System Administrator", offered)
        self.assertNotIn("Requester", offered)  # holds ticket permissions the helper does not have
        page = self.client.get(reverse("accounts:user_update", args=[self.plain.pk])).content.decode()
        self.assertIn("Example directory reader", page)
        self.assertNotIn(f'value="{self.admin_role.pk}"', page)

    def test_cannot_give_themselves_the_administrator_role(self):
        r = self.client.post(reverse("accounts:user_update", args=[self.helper.pk]),
                             self.form_data(self.helper, [self.helper_role, self.admin_role]))
        self.assertEqual(r.status_code, 200)  # form error, nothing saved
        self.assertFalse(self.helper.groups.filter(pk=self.admin_role.pk).exists())
        self.assertFalse(User.objects.get(pk=self.helper.pk).has_perm("operations.view_systemstatus"))

    def test_can_still_manage_users_within_own_permissions(self):
        r = self.client.post(reverse("accounts:user_update", args=[self.plain.pk]), self.form_data(self.plain, [self.small_role]))
        self.assertEqual(r.status_code, 302)
        self.assertEqual(list(self.plain.groups.values_list("name", flat=True)), ["Example directory reader"])
        self.assertEqual(self.client.get(reverse("accounts:user_password_reset", args=[self.reader.pk])).status_code, 200)

    def test_cannot_edit_reset_or_deactivate_more_powerful_users(self):
        for name in ("accounts:user_update", "accounts:user_password_reset"):
            self.assertEqual(self.client.get(reverse(name, args=[self.admin.pk])).status_code, 403, name)
            self.assertEqual(self.client.post(reverse(name, args=[self.admin.pk]), {
                "new_password1": "Another-Example-9", "new_password2": "Another-Example-9"}).status_code, 403, name)
        self.assertEqual(self.client.post(reverse("accounts:user_toggle_active", args=[self.admin.pk])).status_code, 403)
        self.admin.refresh_from_db()
        self.assertTrue(self.admin.is_active)
        self.assertTrue(self.admin.check_password(PW))

    def test_deactivated_administrator_is_still_protected(self):
        User.objects.filter(pk=self.admin.pk).update(is_active=False)
        self.assertEqual(self.client.get(reverse("accounts:user_password_reset", args=[self.admin.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("accounts:user_toggle_active", args=[self.admin.pk])).status_code, 403)
        self.assertFalse(User.objects.get(pk=self.admin.pk).is_active)

    def test_pages_offer_only_allowed_actions(self):
        listing = self.client.get(reverse("accounts:user_list")).content.decode()
        self.assertNotIn(reverse("accounts:user_update", args=[self.admin.pk]), listing)
        self.assertNotIn(reverse("accounts:user_password_reset", args=[self.admin.pk]), listing)
        self.assertIn(reverse("accounts:user_update", args=[self.plain.pk]), listing)
        detail = self.client.get(reverse("accounts:user_detail", args=[self.admin.pk])).content.decode()
        self.assertEqual(self.client.get(reverse("accounts:user_detail", args=[self.admin.pk])).status_code, 200)
        self.assertNotIn(reverse("accounts:user_update", args=[self.admin.pk]), detail)
        self.assertNotIn(reverse("accounts:user_toggle_active", args=[self.admin.pk]), detail)
        detail = self.client.get(reverse("accounts:user_detail", args=[self.plain.pk])).content.decode()
        self.assertIn(reverse("accounts:user_update", args=[self.plain.pk]), detail)

    def test_list_query_count_does_not_grow_with_users(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def count():
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(reverse("accounts:user_list"))
            return len(ctx)
        before = count()
        for i in range(15):
            make_user(f"extra{i}", "Example directory reader")
        self.assertEqual(count(), before)

    def test_roles_the_actor_cannot_change_are_kept(self):
        form = UserUpdateForm(data=self.form_data(self.admin, [self.small_role]), instance=self.admin, actor=self.helper)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(set(self.admin.groups.values_list("name", flat=True)),
                         {"System Administrator", "Example directory reader"})

    def test_role_deletion_cannot_move_members_to_a_stronger_role(self):
        self.helper_role.permissions.add(*Permission.objects.filter(content_type__app_label="auth",
                                                                     codename__in=["view_group", "delete_group"]))
        doomed = Group.objects.create(name="Example old role")
        make_user("member", "Example old role")
        with self.assertRaises(PermissionDenied):
            account_services.delete_role(actor=User.objects.get(pk=self.helper.pk), role=doomed, replacement=self.admin_role)
        page = self.client.get(reverse("accounts:role_delete", args=[doomed.pk])).content.decode()
        self.assertNotIn(f'<option value="{self.admin_role.pk}"', page)
        self.assertTrue(Group.objects.filter(pk=doomed.pk).exists())

    def test_system_administrator_unchanged(self):
        self.client.login(username="boss", password=PW)
        offered = set(account_services.assignable_roles(self.admin).values_list("pk", flat=True))
        self.assertEqual(offered, set(Group.objects.values_list("pk", flat=True)))
        r = self.client.post(reverse("accounts:user_update", args=[self.plain.pk]), self.form_data(self.plain, [self.admin_role]))
        self.assertEqual(r.status_code, 302)
        self.assertTrue(self.plain.groups.filter(pk=self.admin_role.pk).exists())
        self.assertEqual(self.client.get(reverse("accounts:user_password_reset", args=[self.helper.pk])).status_code, 200)


# ====================================================================== SEC-010
class ClientAddressCheckTests(TestCase):
    def check(self, env, **settings_kw):
        with override_settings(**settings_kw):
            return ops.client_address_check(env)

    def test_proxy_without_trusted_address_warns(self):
        state, detail = self.check({}, SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
                                   AUDIT_TRUST_X_FORWARDED_FOR=False)
        self.assertEqual(state, "warn")
        self.assertIn("WAITRESS_TRUSTED_PROXY", detail)

    def test_trusting_the_header_on_a_public_server_warns(self):
        state, detail = self.check({"SERVER_HOST": "0.0.0.0"}, AUDIT_TRUST_X_FORWARDED_FOR=True)
        self.assertEqual(state, "warn")
        self.assertIn("fake", detail)

    def test_correct_set_ups_are_ok(self):
        proxy = ("HTTP_X_FORWARDED_PROTO", "https")
        self.assertEqual(self.check({"WAITRESS_TRUSTED_PROXY": "127.0.0.1", "SERVER_HOST": "127.0.0.1"},
                                    SECURE_PROXY_SSL_HEADER=proxy, AUDIT_TRUST_X_FORWARDED_FOR=True)[0], "ok")
        self.assertEqual(self.check({"SERVER_HOST": "127.0.0.1"}, SECURE_PROXY_SSL_HEADER=proxy,
                                    AUDIT_TRUST_X_FORWARDED_FOR=True)[0], "ok")
        self.assertEqual(self.check({"SERVER_HOST": "0.0.0.0"}, SECURE_PROXY_SSL_HEADER=None,
                                    AUDIT_TRUST_X_FORWARDED_FOR=False)[0], "ok")

    def test_local_production_server_without_proxy_settings_gets_a_hint(self):
        state, _ = self.check({"SERVER_HOST": "127.0.0.1"}, SECURE_PROXY_SSL_HEADER=None,
                              AUDIT_TRUST_X_FORWARDED_FOR=False, DEBUG=False)
        self.assertEqual(state, "info")

    def test_shown_on_system_status(self):
        titles = {c.title for c in ops.configuration_checks()}
        self.assertIn("Client addresses (sign-in lockout, audit log)", titles)
