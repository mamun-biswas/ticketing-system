"""Remediation phase G2 of the audit of 25 Dec 2026 (POST_PHASE_10_CHANGES section 72).

QUERY-011 date filters of the audit log and login history as time ranges; QUERY-009 (rest) record types one by one;
QUERY-012 role deletion page without queries per member; DATA-002 files of failed saves are deleted.
"""
import io
import os
import random
import shutil
import tempfile
import time
from datetime import date, datetime, timedelta, timezone as fixed_zone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db import DatabaseError, connection, transaction
from django.db.models import Exists, OuterRef
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts import services as account_services
from apps.accounts.models import User
from apps.audit_logs.forms import AuditLogFilterForm
from apps.audit_logs.models import AuditLog, LoginHistory
from apps.audit_logs.views import _apply_dates
from apps.common.stored_files import atomic_with_files, store_file
from apps.incidents.models import Incident
from apps.knowledge_base.models import KBArticle, KBAttachment, KBCategory
from apps.tickets import services
from apps.tickets.models import Category, Ticket, TicketAttachment
from apps.vendors.models import Vendor, VendorDocument

PW = "Invented-Pass1!"


def make_user(name, role=None, **extra):
    user = User.objects.create_user(name, f"{name}@example.test", PW, **extra)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


def entry_at(model, moment, **values):
    with mock.patch("django.utils.timezone.now", return_value=moment):
        return model.objects.create(**values).pk


# ====================================================================== QUERY-011
class DateFilterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        chance = random.Random(11)
        start = datetime(2026, 11, 28, 12, tzinfo=fixed_zone.utc)
        moments = [start + timedelta(minutes=chance.randrange(6 * 24 * 60)) for _ in range(150)]
        for day in range(1, 4):  # the exact limits of the local days
            midnight = datetime(2026, 12, day, tzinfo=ZoneInfo("Asia/Dhaka"))
            moments += [midnight - timedelta(microseconds=1), midnight, midnight + timedelta(microseconds=1)]
        for moment in moments:
            entry_at(AuditLog, moment, action="update", object_repr="Example")
            entry_at(LoginHistory, moment, event="login", username_attempted="example")

    @staticmethod
    def as_before(qs, cd):
        """The filter until 25 Dec 2026."""
        if cd.get("date_from"):
            qs = qs.filter(created_at__date__gte=cd["date_from"])
        if cd.get("date_to"):
            qs = qs.filter(created_at__date__lte=cd["date_to"])
        return qs

    def test_same_entries_as_before(self):
        days = [None] + [date(2026, 11, 27) + timedelta(days=i) for i in range(9)]
        for zone in ("Asia/Dhaka", "America/New_York"):
            with timezone.override(zone):
                for model in (AuditLog, LoginHistory):
                    for first in days:
                        for last in days:
                            cd = {"date_from": first, "date_to": last}
                            new, old = _apply_dates(model.objects.all(), cd), self.as_before(model.objects.all(), cd)
                            self.assertEqual(set(new.values_list("pk", flat=True)), set(old.values_list("pk", flat=True)),
                                             (zone, model.__name__, first, last))

    def test_ends_of_the_calendar(self):
        everything = AuditLog.objects.count()
        for cd, count in (({"date_from": date.min}, everything), ({"date_to": date.max}, everything),
                          ({"date_from": date.max}, 0), ({"date_to": date.min}, 0)):
            self.assertEqual(_apply_dates(AuditLog.objects.all(), cd).count(), count, cd)

    def test_the_index_can_be_used(self):
        sql = str(_apply_dates(AuditLog.objects.all(), {"date_from": date(2026, 12, 1), "date_to": date(2026, 12, 2)}).query)
        condition = sql.split("WHERE", 1)[1].split("ORDER BY")[0].lower()
        self.assertNotIn("django_datetime_cast_date", condition)
        self.assertNotIn("at time zone", condition)
        if connection.vendor == "sqlite":
            rows = _apply_dates(AuditLog.objects.all(), {"date_from": date(2026, 12, 1), "date_to": date(2026, 12, 1)})
            self.assertIn("audit_created_idx", rows.explain())
            self.assertIn("SEARCH", rows.explain())

    def test_pages(self):
        self.client.force_login(make_user("aud", "Auditor"))
        for name, model in (("log_list", AuditLog), ("login_list", LoginHistory)):
            response = self.client.get(reverse(f"audit_logs:{name}"), {"date_from": "2026-12-01", "date_to": "2026-12-01"})
            self.assertEqual(response.context["paginator"].count,
                             self.as_before(model.objects.all(), {"date_from": date(2026, 12, 1), "date_to": date(2026, 12, 1)}).count())
            self.assertGreater(response.context["paginator"].count, 0)


# ====================================================================== QUERY-009 (rest)
class RecordTypeListTests(TestCase):
    def test_same_types_in_the_same_order(self):
        for model in (Ticket, User, Vendor, KBArticle):
            for number in ("7", "12"):
                AuditLog.objects.create(action="update", content_type=ContentType.objects.get_for_model(model), object_id=number)
        AuditLog.objects.create(action="other", object_repr="without a type")
        before = ContentType.objects.filter(Exists(AuditLog.objects.filter(content_type=OuterRef("pk")))).order_by("app_label", "model")
        queryset = AuditLogFilterForm().fields["model"].queryset
        self.assertEqual(list(queryset), list(before))
        self.assertEqual(len(queryset), 4)
        self.assertIn("LIMIT 1", str(queryset.query))
        ticket_type = ContentType.objects.get_for_model(Ticket)
        self.assertEqual(AuditLogFilterForm({"model": ticket_type.pk}).fields["model"].clean(ticket_type.pk), ticket_type)
        self.assertFalse(AuditLogFilterForm({"model": ContentType.objects.get_for_model(Incident).pk}).is_valid())


# ====================================================================== QUERY-012
class RoleMembersTests(TestCase):
    def setUp(self):
        self.root = make_user("root", is_superuser=True)
        self.role = Group.objects.create(name="Custom")
        self.category = Category.objects.filter(parent=None).first()

    def add_members(self, first, last):
        extra = [Group.objects.get(name=n) for n in ("Support Staff", "Auditor", "Requester")]
        for i in range(first, last):
            user = make_user(f"m{i:02d}")
            user.groups.add(self.role, *extra[:i % 4])
            for n in range(i % 3):
                Ticket.objects.create(number=f"X-{i}-{n}", title="T", description="d", category=self.category, requester=self.root,
                                      assignee=user, status=("open", "closed")[n % 2])
                Incident.objects.create(number=f"I-{i}-{n}", title="I", description="d", reported_by=self.root, owner=user,
                                        status=("investigating", "resolved")[n % 2])

    @staticmethod
    def as_before(member, role):
        """The three queries per member until 25 Dec 2026."""
        return (list(member.groups.exclude(pk=role.pk).order_by("name").values_list("name", flat=True)),
                Ticket.objects.filter(assignee=member, status__in=services.ACTIVE_STATUSES).count(),
                Incident.objects.filter(owner=member).exclude(status__in=("resolved", "closed")).count())

    def test_same_figures(self):
        self.add_members(0, 12)
        members = account_services.role_members(self.root, self.role)
        self.assertEqual([m.username for m in members], [f"m{i:02d}" for i in range(12)])
        for m in members:
            self.assertEqual((m.other_roles, m.open_tickets, m.open_incidents), self.as_before(m, self.role), m.username)

    def test_query_count_does_not_grow_with_the_members(self):
        self.client.force_login(self.root)
        url, counts = reverse("accounts:role_delete", args=[self.role.pk]), []
        self.add_members(0, 3)
        self.client.get(url)
        for last in (3, 15):
            self.add_members(3, last)
            with CaptureQueriesContext(connection) as queries:
                self.assertEqual(self.client.get(url).status_code, 200)
            counts.append(len(queries))
        self.assertEqual(counts[0], counts[1])


# ====================================================================== DATA-002
class FilesOfFailedSavesTests(TestCase):
    def setUp(self):
        self.media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.media, True)
        override = override_settings(MEDIA_ROOT=self.media)
        override.enable()
        self.addCleanup(override.disable)
        self.root = make_user("root", is_superuser=True)
        self.client.force_login(self.root)
        self.category = Category.objects.filter(parent=None).first()
        self.ticket = services.create_ticket(actor=self.root, requester=self.root, title="T", description="d", category=self.category)

    def files(self):
        return sorted(p.relative_to(self.media).as_posix() for p in Path(self.media).rglob("*") if p.is_file())

    @staticmethod
    def upload(name="a.txt"):
        return SimpleUploadedFile(name, b"invented text", content_type="text/plain")

    def forms(self):
        """(where the save fails, address, form data) for every page that stores files."""
        vendor = Vendor.objects.create(name="Example Vendor", status="active")
        category = KBCategory.objects.first()
        article = KBArticle.objects.create(title="Guide", slug="guide", summary="s", body="old", author=self.root, category=category)
        text = {"title": "Guide", "article_type": "faq", "category": category.pk, "summary": "s", "body": "new", "audience": "everyone"}
        return (
            ("apps.tickets.services.log_action", reverse("tickets:ticket_create"),
             {"title": "T", "description": "d", "category": self.category.pk, "priority": "low"}, 2),
            ("apps.tickets.services.log_action", reverse("tickets:ticket_comment", args=[self.ticket.pk]), {"body": "Hello"}, 2),
            ("apps.knowledge_base.services.log_action", reverse("kb:article_create"), text, 2),
            ("apps.knowledge_base.services.log_action", reverse("kb:article_edit", args=[article.pk]), text, 2),
            ("apps.vendors.views.log_changes", reverse("vendors:document_create", args=[vendor.pk]),
             {"title": "Paper", "doc_type": VendorDocument._meta.get_field("doc_type").choices[0][0]}, 1))

    def test_failed_save_leaves_no_file_and_a_good_one_keeps_it(self):
        self.client.raise_request_exception = False
        for target, url, data, count in self.forms():
            send = lambda: self.client.post(url, {**data, "file": [self.upload(f"{n}.txt") for n in range(count)]})  # noqa: B023, E731
            before = self.files()
            with mock.patch(target, side_effect=RuntimeError("invented failure")):
                self.assertEqual(send().status_code, 500, url)
            self.assertEqual(self.files(), before, url)
            self.assertEqual(send().status_code, 302, url)
            self.assertEqual(len(self.files()), len(before) + count, url)
        records = [*TicketAttachment.objects.all(), *KBAttachment.objects.all(), *VendorDocument.objects.all()]
        self.assertEqual(sorted(r.file.name for r in records), self.files())
        for record in records:
            with record.file.open("rb") as handle:
                self.assertEqual(handle.read(), b"invented text")

    def test_record_that_cannot_be_written(self):
        with mock.patch.object(TicketAttachment, "save", side_effect=DatabaseError("invented failure")):
            with self.assertRaises(DatabaseError):
                self.client.post(reverse("tickets:ticket_comment", args=[self.ticket.pk]), {"body": "Hello", "file": self.upload()})
        self.assertEqual((self.files(), self.ticket.comments.count()), ([], 0))

    def attach(self, name):
        attachment = TicketAttachment(ticket=self.ticket, file=self.upload(name), original_name=name, content_type="text/plain", size=1)
        store_file(attachment)
        attachment.save()
        return attachment.file.name

    def test_nested_blocks(self):
        with atomic_with_files():
            kept = self.attach("kept.txt")
            with self.assertRaises(RuntimeError), atomic_with_files():
                self.attach("inner.txt")
                raise RuntimeError
            self.assertEqual(self.files(), [kept])
        with self.assertRaises(RuntimeError), atomic_with_files():
            with atomic_with_files():
                self.attach("inner.txt")
            raise RuntimeError  # the inner block was fine, but its record is rolled back too
        self.assertEqual((self.files(), TicketAttachment.objects.get().file.name), ([kept], kept))

    def test_file_is_kept_when_only_the_commit_fails(self):
        """Then it is not certain that the record is missing: a file with a record must never be deleted."""
        class CommitFails(transaction.Atomic):
            def __exit__(self, *args):
                super().__exit__(*args)
                raise DatabaseError("connection lost during commit")
        with mock.patch("apps.common.stored_files.transaction.atomic", lambda: CommitFails(None, True, False)):
            with self.assertRaises(DatabaseError), atomic_with_files():
                name = self.attach("a.txt")
        self.assertEqual((self.files(), TicketAttachment.objects.get().file.name), ([name], name))

    def test_file_that_cannot_be_deleted_does_not_hide_the_error(self):
        with mock.patch("django.core.files.storage.FileSystemStorage.delete", side_effect=PermissionError("in use")), \
                self.assertLogs("apps.common.stored_files", "WARNING"), self.assertRaises(RuntimeError), atomic_with_files():
            self.attach("a.txt")
            raise RuntimeError

    def test_command_lists_files_without_a_record_and_deletes_nothing(self):
        def run(**options):
            out = io.StringIO()
            call_command("list_unused_files", stdout=out, **options)
            return out.getvalue()
        used = self.attach("used.txt")
        self.assertIn("Every uploaded file has a record.", run(minutes=0))
        lost, fresh = Path(self.media, "vendor_documents", "9", "lost.pdf"), Path(self.media, "ticket_attachments", "1", "fresh.txt")
        for path in (lost, fresh, Path(self.media, "previews", "x.pdf")):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * 2048)
        old = time.time() - 7200
        os.utime(lost, (old, old))
        before, text = self.files(), run()
        self.assertIn("vendor_documents/9/lost.pdf  2.0 KB", text)
        self.assertIn("1 file(s) without a record", text)
        for name in (used, "fresh.txt", "previews"):  # in use; perhaps being saved right now; made again on demand
            self.assertNotIn(name, text)
        self.assertEqual(self.files(), before)
