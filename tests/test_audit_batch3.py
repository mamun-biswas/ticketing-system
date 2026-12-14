"""Technical audit Batch 3 (Dec 2026): DB-001 / QUERY-003 (indexes, recent activity), PERF-001 (PDF cells),
SEC-002 (Content-Security-Policy). ARCH-002 is in test_notifications_background_email.py, TEST-002 in test_volume.py.
Invented data only."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from apps.common import middleware as mw
from apps.dashboard import services as ds
from apps.reports import exporters
from apps.reports.services import Column, ReportResult, Section
from apps.tickets import services as ts
from apps.tickets.models import Category, Ticket, TicketHistory
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"


def make_user(username, role, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, first_name=username.title(),
                                    last_name="Example", **kw)
    user.groups.add(Group.objects.get(name=role))
    return User.objects.get(pk=user.pk)


# ------------------------------------------------------------------ DB-001, QUERY-003
class IndexTests(TestCase):
    def indexes(self, table):
        with connection.cursor() as cursor:
            return connection.introspection.get_constraints(cursor, table)

    def test_requester_has_exactly_one_index(self):
        found = [name for name, c in self.indexes(Ticket._meta.db_table).items()
                 if c["index"] and c["columns"] == ["requester_id"]]
        self.assertEqual(len(found), 1, found)  # the foreign key's own index; ticket_requester_idx removed
        self.assertNotIn("ticket_requester_idx", self.indexes(Ticket._meta.db_table))

    def test_history_has_created_index(self):
        c = self.indexes(TicketHistory._meta.db_table)["tickethist_created_idx"]
        self.assertEqual(c["columns"], ["created_at", "id"])


class RecentActivityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.vendor = Vendor.objects.create(name="Acme Software", status="active")
        cls.admin = make_user("ada", "System Administrator")
        cls.manager = make_user("mira", "Ticket Manager")
        cls.auditor = make_user("audi", "Auditor")
        cls.requester = make_user("rafi", "Requester")
        cls.requester2 = make_user("rina", "Requester")
        cls.vuser = make_user("vik", "Vendor User", vendor=cls.vendor)
        cat = Category.objects.create(name="Example category")
        for i in range(12):
            requester = cls.requester if i % 2 else cls.requester2
            t = ts.create_ticket(actor=requester, requester=requester, title=f"Example {i}", description="Example.",
                                 category=cat)
            if i % 3 == 0:
                Ticket.objects.filter(pk=t.pk).update(vendor=cls.vendor)
            ts.change_status(ticket=Ticket.objects.get(pk=t.pk), actor=cls.manager, new_status=Ticket.Status.OPEN)

    @staticmethod
    def previous(user, qs, limit):
        hidden = [f for f, perm in ts.GATED_HISTORY_FIELDS.items() if not user.has_perm(perm)]
        rows = TicketHistory.objects.filter(ticket__in=qs.values("pk"))
        if hidden:
            rows = rows.exclude(field__in=hidden)
        return list(rows.order_by("-created_at", "-id")[:limit])

    def test_same_rows_as_previous_query_for_every_role(self):
        for user in (self.admin, self.manager, self.auditor, self.requester, self.requester2, self.vuser):
            qs = ts.visible_tickets(user)
            for limit in (3, 50):
                with self.subTest(user=user.username, limit=limit):
                    self.assertEqual([r.pk for r in ds.recent_activity(user, qs, limit)],
                                     [r.pk for r in self.previous(user, qs, limit)])

    def test_sees_every_ticket(self):
        self.assertTrue(ts.sees_every_ticket(self.admin))
        self.assertFalse(ts.sees_every_ticket(self.requester))
        self.assertFalse(ts.sees_every_ticket(self.vuser))  # whatever permissions a vendor user has


# ------------------------------------------------------------------ PERF-001
class PdfCellTests(SimpleTestCase):
    def build(self, rows, kind="text"):
        result = ReportResult("example", "Example report")
        result.sections.append(Section("Rows", [Column("Name", kind), Column("Count", "int")], rows))
        captured = {}
        from reportlab import platypus
        real = platypus.LongTable

        def capture(data, *args, **kwargs):
            captured["data"], captured["widths"] = data, kwargs.get("colWidths")
            return real(data, *args, **kwargs)
        with mock.patch.object(platypus, "LongTable", side_effect=capture):
            body = exporters.to_pdf(result)
        self.assertTrue(body.startswith(b"%PDF"))
        return captured["data"][1:], captured["widths"]

    def test_short_text_is_plain(self):
        cells, _ = self.build([["Printer & <scanner>", 3]])
        self.assertEqual(cells[0], ["Printer & <scanner>", "3"])  # plain text is drawn as is (no escaping needed)

    def test_long_text_is_wrapped_within_the_column(self):
        from reportlab.pdfbase.pdfmetrics import stringWidth
        title = "The quarterly network report does not print from the second floor printer " * 3
        cells, widths = self.build([[title, 1]])
        self.assertIsInstance(cells[0][0], str)
        lines = cells[0][0].split("\n")
        self.assertGreater(len(lines), 1)
        self.assertTrue(all(stringWidth(line, "Helvetica", 7.5) <= widths[0] - 2 * exporters.CELL_PADDING for line in lines))
        self.assertEqual(" ".join(lines), " ".join(title.split()))  # same words, whitespace collapsed like a Paragraph

    def test_paragraph_kept_where_plain_text_cannot_match(self):
        from reportlab.platypus import Paragraph
        long_word = "x" * 400  # wider than the column: a Paragraph splits it
        cells, _ = self.build([[long_word, 1], ["Smart quotes “ok” fit cp1252", 2], ["中文", 3]])
        self.assertIsInstance(cells[0][0], Paragraph)
        self.assertIsInstance(cells[1][0], str)
        self.assertIsInstance(cells[2][0], Paragraph)

    def test_bangla_uses_shaped_paragraph(self):
        from reportlab.platypus import Paragraph
        bangla, _ = exporters.bangla_font_status()
        cells, _ = self.build([["নেটওয়ার্ক সমস্যা", 1]])
        if bangla:
            self.assertIsInstance(cells[0][0], Paragraph)


# ------------------------------------------------------------------ SEC-002
class ContentSecurityPolicyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = make_user("ada", "System Administrator")

    def test_policy_on_pages(self):
        for url in ("/accounts/login/",):
            with self.subTest(url=url):
                csp = self.client.get(url)["Content-Security-Policy"]
                self.assertIn("script-src 'self'", csp)
                self.assertNotIn("unsafe-inline' ;", csp)
                self.assertNotIn("script-src 'self' 'unsafe", csp)
                self.assertIn("frame-ancestors 'none'", csp)
                self.assertIn("object-src 'none'", csp)
        self.client.force_login(self.admin)
        self.assertIn("Content-Security-Policy", self.client.get("/"))
        self.assertIn("Content-Security-Policy", self.client.get("/no-such-page/"))  # error pages too

    def test_only_documents_that_can_run_scripts(self):
        from django.http import FileResponse, HttpResponse, JsonResponse
        import io
        cases = [(HttpResponse("<p>x</p>"), True), (HttpResponse("x", content_type="image/svg+xml"), True),
                 (JsonResponse({"a": 1}), False), (HttpResponse("x", content_type="text/plain"), False),
                 (FileResponse(io.BytesIO(b"%PDF-1.4"), content_type="application/pdf"), False),  # browser PDF viewer
                 (HttpResponse(b"x", content_type="image/png"), False)]
        for response, expected in cases:
            with self.subTest(content_type=response["Content-Type"]):
                result = mw.ContentSecurityPolicyMiddleware(lambda request, r=response: r)(None)
                self.assertEqual("Content-Security-Policy" in result, expected)

    def test_preview_keeps_its_own_sandbox_policy(self):
        from django.http import HttpResponse
        from apps.common.file_views import PREVIEW_CSP, preview_headers
        middleware = mw.ContentSecurityPolicyMiddleware(lambda request: preview_headers(HttpResponse("x")))
        self.assertEqual(middleware(None)["Content-Security-Policy"], PREVIEW_CSP)

    def test_modes(self):
        from django.http import HttpResponse
        for mode, header in (("enforce", "Content-Security-Policy"), ("report-only", "Content-Security-Policy-Report-Only")):
            with self.subTest(mode=mode), override_settings(CSP_MODE=mode):
                response = mw.ContentSecurityPolicyMiddleware(lambda request: HttpResponse("x"))(None)
                self.assertEqual(response[header], mw.CONTENT_SECURITY_POLICY)
        with override_settings(CSP_MODE="off"):
            response = mw.ContentSecurityPolicyMiddleware(lambda request: HttpResponse("x"))(None)
            self.assertNotIn("Content-Security-Policy", response)
            self.assertNotIn("Content-Security-Policy-Report-Only", response)

    def test_templates_have_no_inline_scripts_or_handlers(self):
        """The policy allows only scripts from our own files: keep templates free of inline code."""
        import re
        from pathlib import Path
        from django.conf import settings
        bad = []
        for path in Path(settings.BASE_DIR, "templates").rglob("*.html"):
            text = path.read_text(encoding="utf-8")
            for m in re.finditer(r"<script\b([^>]*)>(.*?)</script>", text, re.S):
                attrs, body = m.groups()
                if "src=" not in attrs and "application/json" not in attrs and body.strip():
                    bad.append(f"{path.name}: inline <script>")
            if re.search(r"\son[a-z]+\s*=\s*[\"']", text):
                bad.append(f"{path.name}: inline event handler")
            if "javascript:" in text:
                bad.append(f"{path.name}: javascript: URL")
        self.assertEqual(bad, [])

    def test_setting_validated(self):
        import os
        import subprocess
        import sys
        from django.conf import settings
        env = dict(os.environ, CSP_MODE="sometimes")
        out = subprocess.run([sys.executable, "-c", "import django, os; os.environ.setdefault('DJANGO_SETTINGS_MODULE', "
                              "'config.settings'); django.setup()"], cwd=settings.BASE_DIR, env=env, capture_output=True,
                             text=True, timeout=60)
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("CSP_MODE must be", out.stderr)


class ResponseTimeTests(TestCase):
    """The dashboard still renders for every role with the batch's changes together (smoke test)."""

    def test_dashboard_for_each_role(self):
        for role in ("System Administrator", "Ticket Manager", "Support Staff", "Requester", "Auditor", "Vendor Manager"):
            user = make_user(role.split()[0].lower() + "x", role)
            self.client.force_login(user)
            with self.subTest(role=role):
                self.assertEqual(self.client.get(reverse("dashboard:home")).status_code, 200)
