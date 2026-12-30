import shutil
import tempfile
from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.audit_logs.models import AuditAction, AuditLog
from apps.common.uploads import ALLOWED_TYPES, sanitize_filename, validate_upload
from apps.vendors.models import Vendor, VendorContact, VendorContract, VendorDocument, VendorService

User = get_user_model()
PW = "Str0ng-Test-Pass!"
PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF"
TODAY = timezone.localdate()


def make_user(username, role=None, perms=()):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW)
    if role:
        user.groups.add(Group.objects.get(name=role))
    if perms:
        group = Group.objects.create(name=f"custom-{username}")
        group.permissions.add(*Permission.objects.filter(codename__in=perms))
        user.groups.add(group)
    return user


def upload(name="contract.pdf", content=PDF):
    return SimpleUploadedFile(name, content, content_type="application/octet-stream")


def make_vendor(name="Acme Software", **kw):
    return Vendor.objects.create(name=name, **kw)


def make_contract(vendor, no="C-001", start=None, end=None, status="active", **kw):
    return VendorContract.objects.create(vendor=vendor, contract_no=no, title=f"Contract {no}",
                                         start_date=start or TODAY - timedelta(days=100),
                                         end_date=end or TODAY + timedelta(days=265), status=status, **kw)


class MediaTestCase(TestCase):
    """Uses a throw-away MEDIA_ROOT so tests never touch real uploads."""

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


# ------------------------------------------------------------------ upload validation
class UploadValidationTests(TestCase):
    def test_accepts_whitelisted_types(self):
        cases = {"a.pdf": PDF, "b.PNG": b"\x89PNG\r\n\x1a\n....", "c.docx": b"PK\x03\x04....", "d.txt": "héllo".encode(),
                 "e.csv": b"a,b\n1,2\n", "f.xls": b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1...", "g.jpg": b"\xff\xd8\xff\xe0abc"}
        for name, content in cases.items():
            info = validate_upload(upload(name, content))
            self.assertEqual(info.display_name, name)
            self.assertEqual(info.size, len(content))

    def test_rejects_dangerous_or_unknown_extensions(self):
        for name in ["run.exe", "page.html", "image.svg", "script.js", "noext", "evil.pdf.exe", "archive.zip", "x.php"]:
            with self.assertRaises(ValidationError, msg=name):
                validate_upload(upload(name, PDF))

    def test_rejects_content_that_does_not_match_extension(self):
        with self.assertRaises(ValidationError):
            validate_upload(upload("fake.pdf", b"MZ\x90\x00 this is an exe"))
        with self.assertRaises(ValidationError):
            validate_upload(upload("fake.docx", PDF))
        with self.assertRaises(ValidationError):
            validate_upload(upload("bin.txt", b"abc\x00def"))
        with self.assertRaises(ValidationError):
            validate_upload(upload("latin.csv", "é,ü\n".encode("latin-1") * 10))

    def test_rejects_empty_and_oversized(self):
        with self.assertRaises(ValidationError):
            validate_upload(upload("empty.pdf", b""))
        with override_settings(MAX_UPLOAD_SIZE_BYTES=50):
            with self.assertRaises(ValidationError) as ctx:
                validate_upload(upload("big.pdf", PDF + b"x" * 100))
            self.assertIn("too large", str(ctx.exception))

    def test_validation_leaves_file_readable(self):
        f = upload()
        validate_upload(f)
        self.assertEqual(f.read(), PDF)

    def test_sanitize_filename(self):
        self.assertEqual(sanitize_filename("../../etc/passwd"), "passwd")
        self.assertEqual(sanitize_filename("C:\\temp\\Report <1>.pdf"), "Report _1_.pdf")
        self.assertEqual(sanitize_filename("..."), "file")
        self.assertTrue(sanitize_filename("x" * 400 + ".pdf").endswith(".pdf"))
        self.assertLessEqual(len(sanitize_filename("x" * 400 + ".pdf")), 150)
        self.assertEqual(sanitize_filename(""), "file")

    def test_no_executable_types_in_whitelist(self):
        for ext in [".exe", ".bat", ".js", ".html", ".svg", ".php", ".sh", ".zip"]:
            self.assertNotIn(ext, ALLOWED_TYPES)


# ------------------------------------------------------------------ models
class ModelTests(MediaTestCase):
    def test_vendor_name_unique_case_insensitive_and_registration_no(self):
        make_vendor("Acme", registration_no="R-1")
        with self.assertRaises(ValidationError):
            Vendor(name="ACME").full_clean()
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_vendor("Other", registration_no="R-1")
        make_vendor("Blank1")
        make_vendor("Blank2")  # blank registration numbers never clash

    def test_only_one_primary_contact_per_vendor(self):
        v = make_vendor()
        VendorContact.objects.create(vendor=v, name="A", phone="01700000000", is_primary=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            VendorContact.objects.create(vendor=v, name="B", phone="01700000001", is_primary=True)
        other = make_vendor("Other")
        VendorContact.objects.create(vendor=other, name="C", phone="01700000002", is_primary=True)

    def test_contract_constraints(self):
        v = make_vendor()
        make_contract(v, "C-1")
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_contract(v, "c-1")
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_contract(v, "C-2", start=TODAY, end=TODAY - timedelta(days=1))
        with self.assertRaises(IntegrityError), transaction.atomic():
            make_contract(v, "C-3", value=Decimal("-1"))

    def test_contract_effective_status(self):
        v = make_vendor()
        expired = make_contract(v, "E", start=TODAY - timedelta(days=400), end=TODAY - timedelta(days=1))
        soon = make_contract(v, "S", end=TODAY + timedelta(days=10))
        later = make_contract(v, "L", end=TODAY + timedelta(days=200))
        draft = make_contract(v, "D", end=TODAY - timedelta(days=5), status="draft")
        self.assertEqual(expired.effective_status, "expired")
        self.assertTrue(soon.is_expiring_soon)
        self.assertEqual(soon.days_to_expiry, 10)
        self.assertFalse(later.is_expiring_soon)
        self.assertEqual(draft.effective_status, "draft")
        self.assertFalse(expired.is_expiring_soon)

    def test_document_storage_path_is_random_and_per_vendor(self):
        v = make_vendor()
        doc = VendorDocument.objects.create(vendor=v, title="T", file=upload("My Secret Contract.pdf"),
                                            original_name="My Secret Contract.pdf", content_type="application/pdf", size=len(PDF))
        self.assertTrue(doc.file.name.startswith(f"vendor_documents/{v.pk}/"))
        self.assertNotIn("Secret", doc.file.name)
        self.assertTrue(doc.file.name.endswith(".pdf"))

    def test_file_removed_from_disk_when_record_deleted(self):
        v = make_vendor()
        doc = VendorDocument.objects.create(vendor=v, title="T", file=upload(), original_name="c.pdf",
                                            content_type="application/pdf", size=len(PDF))
        storage, name = doc.file.storage, doc.file.name
        self.assertTrue(storage.exists(name))
        with self.captureOnCommitCallbacks(execute=True):
            doc.delete()
        self.assertFalse(storage.exists(name))

    def test_vendor_and_contract_are_protected_from_deletion(self):
        v = make_vendor()
        make_contract(v)
        from django.db.models import ProtectedError
        with self.assertRaises(ProtectedError):
            v.delete()


# ------------------------------------------------------------------ roles / permissions
class RolePermissionTests(MediaTestCase):
    def codes(self, role):
        return set(Group.objects.get(name=role).permissions.filter(content_type__app_label="vendors")
                   .values_list("codename", flat=True))

    def test_role_grants(self):
        full = {f"{a}_{m}" for m in ["vendor", "vendorcontact", "vendorservice", "vendorcontract", "vendordocument"]
                for a in ["view", "add", "change"]} | {"view_confidential_document"}
        self.assertEqual(self.codes("System Administrator"), full)
        self.assertEqual(self.codes("Vendor Manager"), full)
        self.assertEqual(self.codes("Auditor"), {c for c in full if c.startswith("view_")})
        self.assertEqual(self.codes("Ticket Manager"), {"view_vendor", "view_vendorcontact", "view_vendorservice"})
        self.assertEqual(self.codes("Support Staff"), {"view_vendor", "view_vendorcontact", "view_vendorservice"})
        self.assertEqual(self.codes("Requester"), set())

    def test_nobody_gets_delete_permissions(self):
        for role in Group.objects.values_list("name", flat=True):
            self.assertFalse({c for c in self.codes(role) if c.startswith("delete_")}, role)

    def setUp(self):
        self.vendor = make_vendor()
        self.contract = make_contract(self.vendor)
        self.doc = VendorDocument.objects.create(vendor=self.vendor, title="D", file=upload(), original_name="d.pdf",
                                                 content_type="application/pdf", size=len(PDF))

    def urls(self):
        v = self.vendor.pk
        return {
            "list": reverse("vendors:vendor_list"), "detail": reverse("vendors:vendor_detail", args=[v]),
            "create": reverse("vendors:vendor_create"), "update": reverse("vendors:vendor_update", args=[v]),
            "contact_new": reverse("vendors:contact_create", args=[v]), "service_new": reverse("vendors:service_create", args=[v]),
            "contract_list": reverse("vendors:contract_list"), "contract_detail": reverse("vendors:contract_detail", args=[self.contract.pk]),
            "contract_new": reverse("vendors:contract_create", args=[v]), "doc_new": reverse("vendors:document_create", args=[v]),
            "doc_download": reverse("vendors:document_download", args=[self.doc.pk]),
        }

    def test_anonymous_redirected_everywhere(self):
        for name, url in self.urls().items():
            r = self.client.get(url)
            self.assertEqual(r.status_code, 302, name)
            self.assertIn(reverse("accounts:login"), r["Location"])

    def check(self, username, expected):
        self.client.login(username=username, password=PW)
        for name, url in self.urls().items():
            self.assertEqual(self.client.get(url).status_code, expected[name], f"{username}:{name}")

    def test_requester_has_no_access(self):
        make_user("req", "Requester")
        self.check("req", {k: 403 for k in self.urls()})

    def test_support_staff_read_only_basic(self):
        make_user("sup", "Support Staff")
        exp = {k: 403 for k in self.urls()}
        exp.update(list=200, detail=200)
        self.check("sup", exp)

    def test_auditor_read_everything_but_cannot_change(self):
        make_user("aud", "Auditor")
        exp = {k: 403 for k in self.urls()}
        exp.update(list=200, detail=200, contract_list=200, contract_detail=200, doc_download=200)
        self.check("aud", exp)

    def test_vendor_manager_full_access(self):
        make_user("vm", "Vendor Manager")
        self.check("vm", {k: 200 for k in self.urls()})

    def test_detail_sections_follow_permissions(self):
        make_user("sup", "Support Staff")
        self.client.login(username="sup", password=PW)
        html = self.client.get(reverse("vendors:vendor_detail", args=[self.vendor.pk])).content.decode()
        self.assertIn("Contact persons", html)
        self.assertIn("Services provided", html)
        self.assertNotIn("Contracts</div>", html)
        self.assertNotIn(">Documents", html)
        self.assertNotIn("Edit</a>", html)
        make_user("vm", "Vendor Manager")
        self.client.login(username="vm", password=PW)
        html = self.client.get(reverse("vendors:vendor_detail", args=[self.vendor.pk])).content.decode()
        self.assertIn("Documents", html)
        self.assertIn("Add contract", html)

    def test_sidebar_entries(self):
        make_user("req", "Requester")
        self.client.login(username="req", password=PW)
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertNotIn(reverse("vendors:vendor_list"), html)
        make_user("vm", "Vendor Manager")
        self.client.login(username="vm", password=PW)
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertIn(reverse("vendors:vendor_list"), html)
        self.assertIn(reverse("vendors:contract_list"), html)

    def test_post_endpoints_enforce_permissions(self):
        make_user("sup", "Support Staff")
        contact = VendorContact.objects.create(vendor=self.vendor, name="C", phone="01711111111")
        self.client.login(username="sup", password=PW)
        self.assertEqual(self.client.post(reverse("vendors:contact_toggle_active", args=[contact.pk])).status_code, 403)
        self.assertEqual(self.client.post(reverse("vendors:document_toggle_active", args=[self.doc.pk])).status_code, 403)
        self.assertEqual(self.client.get(reverse("vendors:contact_toggle_active", args=[contact.pk])).status_code, 405)
        contact.refresh_from_db()
        self.assertTrue(contact.is_active)


# ------------------------------------------------------------------ vendor CRUD, children
class VendorFlowTests(MediaTestCase):
    def setUp(self):
        self.vm = make_user("vm", "Vendor Manager")
        self.client.login(username="vm", password=PW)

    def entries(self, **kw):
        return AuditLog.objects.filter(**kw)

    def test_create_vendor_audited(self):
        r = self.client.post(reverse("vendors:vendor_create"), {
            "name": " Acme Software ", "registration_no": "TL-100", "status": "active", "email": "info@acme.test",
            "phone": "+880 2 1234567", "website": "https://acme.test", "address": "Dhaka", "notes": ""})
        v = Vendor.objects.get(name="Acme Software")
        self.assertRedirects(r, reverse("vendors:vendor_detail", args=[v.pk]))
        log = self.entries(action="create", object_id=str(v.pk)).get()
        self.assertEqual(log.actor, self.vm)
        self.assertEqual(log.changes["registration_no"], [None, "TL-100"])

    def test_vendor_validation(self):
        make_vendor("Acme")
        base = {"name": "New", "status": "active", "email": "", "phone": "", "website": "", "address": "", "notes": ""}
        r = self.client.post(reverse("vendors:vendor_create"), {**base, "name": "acme"})
        self.assertContains(r, "already exists")
        for bad in ["javascript:alert(1)", "ftp://x.test", "not a url"]:
            r = self.client.post(reverse("vendors:vendor_create"), {**base, "website": bad})
            self.assertEqual(r.status_code, 200, bad)
        r = self.client.post(reverse("vendors:vendor_create"), {**base, "phone": "abc"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(Vendor.objects.count(), 1)

    def test_update_vendor_logs_diff_and_status_change(self):
        v = make_vendor("Acme", phone="01700000000")
        self.client.post(reverse("vendors:vendor_update", args=[v.pk]), {
            "name": "Acme", "registration_no": "", "status": "suspended", "email": "", "phone": "01700000000",
            "website": "", "address": "", "notes": "late deliveries"})
        log = self.entries(action="update", object_id=str(v.pk)).get()
        self.assertEqual(log.changes["status"], ["active", "suspended"])
        self.assertEqual(log.changes["notes"], [None, "late deliveries"])
        self.assertNotIn("phone", log.changes)

    def test_contact_flow_primary_switching(self):
        v = make_vendor()
        url = reverse("vendors:contact_create", args=[v.pk])
        self.client.post(url, {"name": "First", "designation": "AM", "phone": "01700000001", "email": "", "is_primary": "on", "is_active": "on"})
        self.client.post(url, {"name": "Second", "phone": "", "email": "s@x.test", "is_primary": "on", "is_active": "on"})
        first, second = VendorContact.objects.get(name="First"), VendorContact.objects.get(name="Second")
        self.assertFalse(first.is_primary)
        self.assertTrue(second.is_primary)
        self.assertEqual(self.entries(action="update", object_id=str(first.pk)).get().changes["is_primary"], [True, False])
        self.assertEqual(self.entries(action="create", object_id=str(second.pk)).count(), 1)

    def test_contact_validation(self):
        v = make_vendor()
        url = reverse("vendors:contact_create", args=[v.pk])
        r = self.client.post(url, {"name": "NoWay", "phone": "", "email": "", "is_active": "on"})
        self.assertContains(r, "at least a phone number or an email")
        r = self.client.post(url, {"name": "X", "phone": "01700000001", "is_primary": "on"})  # inactive primary
        self.assertContains(r, "inactive contact cannot be the primary")
        self.assertEqual(VendorContact.objects.count(), 0)

    def test_contact_toggle_rules(self):
        v = make_vendor()
        primary = VendorContact.objects.create(vendor=v, name="P", phone="01711111111", is_primary=True)
        other = VendorContact.objects.create(vendor=v, name="O", phone="01722222222")
        self.client.post(reverse("vendors:contact_toggle_active", args=[primary.pk]))
        primary.refresh_from_db()
        self.assertTrue(primary.is_active)  # primary cannot be deactivated
        self.client.post(reverse("vendors:contact_toggle_active", args=[other.pk]))
        other.refresh_from_db()
        self.assertFalse(other.is_active)
        self.assertEqual(self.entries(action="deactivate", object_id=str(other.pk)).count(), 1)

    def test_service_duplicate_and_toggle(self):
        v = make_vendor()
        other = make_vendor("Other")
        url = reverse("vendors:service_create", args=[v.pk])
        self.client.post(url, {"name": "Hosting", "description": "", "is_active": "on"})
        r = self.client.post(url, {"name": "hosting", "description": "", "is_active": "on"})
        self.assertContains(r, "already has a service")
        self.client.post(reverse("vendors:service_create", args=[other.pk]), {"name": "Hosting", "is_active": "on"})  # other vendor OK
        self.assertEqual(VendorService.objects.count(), 2)
        s = VendorService.objects.get(vendor=v)
        self.client.post(reverse("vendors:service_toggle_active", args=[s.pk]))
        s.refresh_from_db()
        self.assertFalse(s.is_active)

    def test_contract_create_update_and_validation(self):
        v = make_vendor()
        url = reverse("vendors:contract_create", args=[v.pk])
        data = {"contract_no": "CN-1", "title": "Support", "start_date": str(TODAY), "end_date": str(TODAY + timedelta(days=365)),
                "value": "1500000.50", "currency": "BDT", "status": "active", "description": ""}
        r = self.client.post(url, data)
        c = VendorContract.objects.get(contract_no="CN-1")
        self.assertRedirects(r, reverse("vendors:vendor_detail", args=[v.pk]))
        self.assertEqual(c.value, Decimal("1500000.50"))
        self.assertEqual(self.entries(action="create", object_id=str(c.pk)).get().changes["status"], [None, "active"])
        r = self.client.post(url, {**data, "contract_no": "cn-1"})
        self.assertContains(r, "already exists")
        r = self.client.post(url, {**data, "contract_no": "CN-2", "end_date": str(TODAY - timedelta(days=1))})
        self.assertContains(r, "End date cannot be before the start date")
        r = self.client.post(url, {**data, "contract_no": "CN-3", "value": "-5"})
        self.assertEqual(r.status_code, 200)
        r = self.client.post(reverse("vendors:contract_update", args=[c.pk]), {**data, "status": "terminated"})
        self.assertRedirects(r, reverse("vendors:contract_detail", args=[c.pk]))
        self.assertEqual(self.entries(action="update", object_id=str(c.pk)).get().changes["status"], ["active", "terminated"])
        self.assertEqual(VendorContract.objects.count(), 1)

    def test_contract_detail_shows_expiry_warning(self):
        v = make_vendor()
        c = make_contract(v, end=TODAY + timedelta(days=5))
        r = self.client.get(reverse("vendors:contract_detail", args=[c.pk]))
        self.assertContains(r, "Ends in 5 days")


class ContractListTests(MediaTestCase):
    def setUp(self):
        self.vm = make_user("vm", "Vendor Manager")
        self.client.login(username="vm", password=PW)
        self.a, self.b = make_vendor("Alpha"), make_vendor("Beta")
        make_contract(self.a, "A-ACTIVE", end=TODAY + timedelta(days=200))
        make_contract(self.a, "A-SOON", end=TODAY + timedelta(days=20))
        make_contract(self.b, "B-EXPIRED", start=TODAY - timedelta(days=500), end=TODAY - timedelta(days=3))
        make_contract(self.b, "B-DRAFT", status="draft")
        make_contract(self.b, "B-TERM", status="terminated")

    def ids(self, **params):
        r = self.client.get(reverse("vendors:contract_list"), params)
        return {c.contract_no for c in r.context["contracts"]}

    def test_filters(self):
        self.assertEqual(len(self.ids()), 5)
        self.assertEqual(self.ids(status="active"), {"A-ACTIVE", "A-SOON"})
        self.assertEqual(self.ids(status="expired"), {"B-EXPIRED"})
        self.assertEqual(self.ids(status="draft"), {"B-DRAFT"})
        self.assertEqual(self.ids(expiring="30"), {"A-SOON"})
        self.assertEqual(self.ids(expiring="90"), {"A-SOON"})
        self.assertEqual(self.ids(vendor=self.b.pk), {"B-EXPIRED", "B-DRAFT", "B-TERM"})
        self.assertEqual(self.ids(q="soon"), {"A-SOON"})
        self.assertEqual(self.ids(q="beta", status="draft"), {"B-DRAFT"})

    def test_sort_by_end_date_and_bad_params(self):
        r = self.client.get(reverse("vendors:contract_list"), {"sort": "end"})
        ends = [c.end_date for c in r.context["contracts"]]
        self.assertEqual(ends, sorted(ends))
        self.assertEqual(self.client.get(reverse("vendors:contract_list"), {"status": "bogus", "expiring": "x"}).status_code, 200)

    def test_empty_state(self):
        self.assertContains(self.client.get(reverse("vendors:contract_list"), {"q": "nothing-matches"}), "No contracts match")


class VendorListTests(MediaTestCase):
    @classmethod
    def setUpTestData(cls):
        cls.vm = make_user("vm", "Vendor Manager")
        for i in range(25):
            make_vendor(f"Vendor {i:02d}", status="active" if i % 2 else "inactive")
        cls.special = make_vendor("Zeta Systems", registration_no="ZS-9")
        VendorContact.objects.create(vendor=cls.special, name="Rahim Uddin", phone="01711111111", is_primary=True)
        VendorService.objects.create(vendor=cls.special, name="Billing support")
        VendorService.objects.create(vendor=cls.special, name="Retired service", is_active=False)
        make_contract(cls.special, "Z-1", end=TODAY + timedelta(days=10))
        make_contract(cls.special, "Z-2", end=TODAY + timedelta(days=90))
        make_contract(cls.special, "Z-OLD", start=TODAY - timedelta(days=500), end=TODAY - timedelta(days=5))
        make_contract(cls.special, "Z-DRAFT", status="draft")

    def setUp(self):
        self.client.login(username="vm", password=PW)

    def test_pagination_and_sorting(self):
        r = self.client.get(reverse("vendors:vendor_list"))
        self.assertEqual(len(r.context["vendors"]), 20)
        self.assertEqual(len(self.client.get(reverse("vendors:vendor_list"), {"page": 2}).context["vendors"]), 6)
        names = [v.name for v in self.client.get(reverse("vendors:vendor_list"), {"sort": "-name"}).context["vendors"]]
        self.assertEqual(names, sorted(names, reverse=True))
        self.assertEqual(self.client.get(reverse("vendors:vendor_list"), {"sort": "x; drop table"}).context["sort"], "name")

    def test_search_by_name_registration_contact_service(self):
        for q in ["zeta", "ZS-9", "rahim", "billing"]:
            r = self.client.get(reverse("vendors:vendor_list"), {"q": q})
            self.assertEqual([v.name for v in r.context["vendors"]], ["Zeta Systems"], q)

    def test_status_filter(self):
        r = self.client.get(reverse("vendors:vendor_list"), {"status": "inactive"})
        self.assertTrue(all(v.status == "inactive" for v in r.context["vendors"]))

    def test_annotations(self):
        v = self.client.get(reverse("vendors:vendor_list"), {"q": "Zeta"}).context["vendors"][0]
        self.assertEqual(v.active_contracts, 2)  # expired and draft excluded
        self.assertEqual(v.service_count, 1)  # inactive service excluded
        self.assertEqual(v.next_expiry, TODAY + timedelta(days=10))
        self.assertEqual([c.name for c in v.primary_contacts], ["Rahim Uddin"])

    def test_empty_state(self):
        self.assertContains(self.client.get(reverse("vendors:vendor_list"), {"q": "zzzz-none"}), "No vendors found")


# ------------------------------------------------------------------ documents
class DocumentFlowTests(MediaTestCase):
    def setUp(self):
        self.vm = make_user("vm", "Vendor Manager")
        self.client.login(username="vm", password=PW)
        self.vendor = make_vendor()
        self.contract = make_contract(self.vendor)

    def post_doc(self, name="agreement.pdf", content=PDF, **over):
        data = {"title": "Service agreement", "doc_type": "contract", "contract": self.contract.pk,
                "is_confidential": "on", "description": "", "file": upload(name, content)}
        data.update(over)
        return self.client.post(reverse("vendors:document_create", args=[self.vendor.pk]), data)

    def test_upload_stores_file_and_metadata_and_audits(self):
        r = self.post_doc(name="../My Agreement (final).pdf")
        self.assertRedirects(r, reverse("vendors:vendor_detail", args=[self.vendor.pk]))
        doc = VendorDocument.objects.get()
        self.assertEqual(doc.original_name, "My Agreement (final).pdf")
        self.assertEqual((doc.size, doc.content_type, doc.uploaded_by), (len(PDF), "application/pdf", self.vm))
        self.assertTrue(doc.is_confidential)
        self.assertEqual(doc.contract, self.contract)
        self.assertTrue(doc.file.storage.exists(doc.file.name))
        log = AuditLog.objects.get(action="create", object_id=str(doc.pk))
        self.assertEqual(log.changes["file"], [None, "My Agreement (final).pdf"])
        self.assertEqual(log.changes["size_bytes"], [None, len(PDF)])
        self.assertNotIn("vendor_documents/", str(log.changes))

    def test_invalid_uploads_rejected_and_nothing_saved(self):
        for name, content in [("run.exe", b"MZ.."), ("fake.pdf", b"MZ not a pdf"), ("empty.pdf", b"")]:
            r = self.post_doc(name=name, content=content)
            self.assertEqual(r.status_code, 200, name)
        r = self.client.post(reverse("vendors:document_create", args=[self.vendor.pk]),
                             {"title": "No file", "doc_type": "other", "description": ""})
        self.assertContains(r, "This field is required")
        with override_settings(VENDOR_DOCUMENT_MAX_BYTES=20):  # vendor documents have their own limit (25 MB, Dec 2026)
            self.assertContains(self.post_doc(), "too large")
        self.assertEqual(VendorDocument.objects.count(), 0)
        self.assertEqual(AuditLog.objects.filter(action="create", content_type__model="vendordocument").count(), 0)

    def test_cannot_link_document_to_another_vendors_contract(self):
        other_contract = make_contract(make_vendor("Other"), "O-1")
        r = self.post_doc(contract=other_contract.pk)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(VendorDocument.objects.count(), 0)

    def test_edit_metadata_and_archive_restore(self):
        self.post_doc()
        doc = VendorDocument.objects.get()
        r = self.client.post(reverse("vendors:document_update", args=[doc.pk]),
                             {"title": "Renamed", "doc_type": "sla", "contract": "", "description": "x"})
        self.assertRedirects(r, reverse("vendors:vendor_detail", args=[self.vendor.pk]))
        doc.refresh_from_db()
        self.assertEqual((doc.title, doc.doc_type, doc.contract), ("Renamed", "sla", None))
        self.assertTrue(doc.file.storage.exists(doc.file.name))  # file untouched
        log = AuditLog.objects.get(action="update", object_id=str(doc.pk))
        self.assertEqual(log.changes["title"], ["Service agreement", "Renamed"])
        self.client.post(reverse("vendors:document_toggle_active", args=[doc.pk]))
        detail = reverse("vendors:vendor_detail", args=[self.vendor.pk])
        self.assertNotContains(self.client.get(detail), "Renamed")
        self.assertContains(self.client.get(detail, {"archived": "1"}), "Renamed")
        self.client.post(reverse("vendors:document_toggle_active", args=[doc.pk]))
        self.assertContains(self.client.get(detail), "Renamed")

    def test_download_headers_content_and_audit(self):
        self.post_doc()
        doc = VendorDocument.objects.get()
        r = self.client.get(reverse("vendors:document_download", args=[doc.pk]), REMOTE_ADDR="192.0.2.50")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(b"".join(r.streaming_content), PDF)
        self.assertIn("attachment", r["Content-Disposition"])
        self.assertIn("agreement.pdf", r["Content-Disposition"])
        self.assertEqual(r["Content-Type"], "application/pdf")
        self.assertEqual(r["X-Content-Type-Options"], "nosniff")
        self.assertIn("no-store", r["Cache-Control"])
        log = AuditLog.objects.get(action=AuditAction.DOWNLOAD, object_id=str(doc.pk))
        self.assertEqual((log.actor, log.ip_address), (self.vm, "192.0.2.50"))

    def test_missing_file_gives_404_without_audit_entry(self):
        self.post_doc()
        doc = VendorDocument.objects.get()
        doc.file.storage.delete(doc.file.name)
        self.assertEqual(self.client.get(reverse("vendors:document_download", args=[doc.pk])).status_code, 404)
        self.assertEqual(AuditLog.objects.filter(action="download").count(), 0)

    def test_files_are_not_reachable_by_url(self):
        self.post_doc()
        doc = VendorDocument.objects.get()
        for url in (f"/media/{doc.file.name}", f"/{doc.file.name}", f"/static/{doc.file.name}"):
            self.assertEqual(self.client.get(url).status_code, 404, url)
        anon = self.client_class()
        self.assertEqual(anon.get(reverse("vendors:document_download", args=[doc.pk])).status_code, 302)

    def test_confidential_documents_need_extra_permission(self):
        self.post_doc()  # confidential
        self.post_doc(title="Public brochure", is_confidential="")
        conf = VendorDocument.objects.get(title="Service agreement")
        public = VendorDocument.objects.get(title="Public brochure")
        self.assertFalse(public.is_confidential)
        make_user("reader", perms=["view_vendor", "view_vendordocument", "change_vendordocument", "add_vendordocument"])
        self.client.login(username="reader", password=PW)
        r = self.client.get(reverse("vendors:vendor_detail", args=[self.vendor.pk]))
        self.assertEqual([d.title for d in r.context["documents"]], ["Public brochure"])
        self.assertEqual(self.client.get(reverse("vendors:document_download", args=[conf.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("vendors:document_update", args=[conf.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("vendors:document_toggle_active", args=[conf.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("vendors:document_download", args=[public.pk])).status_code, 200)
        # cannot mark documents confidential without the permission: field is not offered
        form_page = self.client.get(reverse("vendors:document_create", args=[self.vendor.pk]))
        self.assertNotContains(form_page, "is_confidential")
        self.post_doc(title="Reader upload", is_confidential="on")
        self.assertFalse(VendorDocument.objects.get(title="Reader upload").is_confidential)
        self.assertEqual(AuditLog.objects.filter(action="download", object_id=str(conf.pk)).count(), 0)

    def test_contract_detail_lists_only_visible_documents(self):
        self.post_doc()  # confidential, linked to contract
        make_user("r2", perms=["view_vendor", "view_vendorcontract", "view_vendordocument"])
        self.client.login(username="r2", password=PW)
        r = self.client.get(reverse("vendors:contract_detail", args=[self.contract.pk]))
        self.assertEqual(list(r.context["documents"]), [])
        self.client.login(username="vm", password=PW)
        r = self.client.get(reverse("vendors:contract_detail", args=[self.contract.pk]))
        self.assertEqual([d.title for d in r.context["documents"]], ["Service agreement"])

    def test_vendor_activity_includes_child_records(self):
        self.post_doc()
        self.client.post(reverse("vendors:contact_create", args=[self.vendor.pk]),
                         {"name": "Zoe", "phone": "01700000009", "is_active": "on"})
        # Vendor Manager has no audit permission -> no activity panel
        self.assertNotIn("recent_activity", self.client.get(reverse("vendors:vendor_detail", args=[self.vendor.pk])).context)
        make_user("aud", "Auditor")
        self.client.login(username="aud", password=PW)
        r = self.client.get(reverse("vendors:vendor_detail", args=[self.vendor.pk]))
        models_seen = {log.content_type.model for log in r.context["recent_activity"]}
        self.assertEqual(models_seen, {"vendordocument", "vendorcontact"})
        self.assertContains(r, "Recent activity")

    def test_admin_cannot_upload_documents_bypassing_validation(self):
        User.objects.create_superuser("root", "root@example.test", PW)
        self.client.login(username="root", password=PW)
        self.assertEqual(self.client.get(reverse("admin:vendors_vendordocument_add")).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:vendors_vendor_changelist")).status_code, 200)

    def test_download_action_appears_in_audit_filter(self):
        from apps.audit_logs.forms import AuditLogFilterForm
        self.assertIn(("download", "Downloaded"), AuditLogFilterForm().fields["action"].choices)

    def test_failed_audit_rolls_back_vendor_creation(self):
        from unittest import mock
        self.client.raise_request_exception = False
        with mock.patch("apps.vendors.views.log_changes", side_effect=RuntimeError("boom")):
            r = self.client.post(reverse("vendors:vendor_create"), {"name": "Ghost", "status": "active", "email": "", "phone": "",
                                                                  "website": "", "address": "", "notes": "", "registration_no": ""})
        self.assertEqual(r.status_code, 500)
        self.assertFalse(Vendor.objects.filter(name="Ghost").exists())
