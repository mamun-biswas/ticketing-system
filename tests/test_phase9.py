"""Phase 9 - Live dashboard, reports and Excel/PDF exports."""
import io
from datetime import date, datetime, timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.db import connection
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Department
from apps.audit_logs.models import AuditAction, AuditLog
from apps.dashboard import services as dash
from apps.incidents import services as iservices
from apps.reports import exporters, services
from apps.reports.forms import ReportFilterForm
from apps.reports.services import ReportFilters
from apps.sla.models import TicketSLA
from apps.tickets import services as tservices
from apps.tickets.models import Category, Ticket, TicketHistory
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"
S = Ticket.Status
P = Ticket.Priority


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


def custom_role(name, *perms):
    group = Group.objects.create(name=name)
    for full in perms:
        app, code = full.split(".")
        group.permissions.add(Permission.objects.get(content_type__app_label=app, codename=code))
    return group


def software():
    return Category.objects.get(name="Software issue", parent__isnull=True)


def aware(y, m, d, h=10):
    return timezone.make_aware(datetime(y, m, d, h, 0))


def detail_pairs(workbook):
    """(label, value) neighbours on the Summary sheet of an Excel report (merged cells: only filled ones count)."""
    pairs = set()
    for row in workbook["Summary"].iter_rows(values_only=True):
        filled = [v for v in row if v not in (None, "")]
        pairs.update(zip(filled, filled[1:]))
    return pairs


class World(TestCase):
    def setUp(self):
        self.ops = Department.objects.create(name="Operations", code="OPS")
        self.field = Department.objects.create(name="Field Team", code="FLD", parent=self.ops)
        self.fin = Department.objects.create(name="Finance", code="FIN")
        self.acme = Vendor.objects.create(name="Acme Software", status="active")
        self.beta = Vendor.objects.create(name="Beta Systems", status="active")
        self.tm, self.adm = make_user("tm", "Ticket Manager"), make_user("adm", "System Administrator")
        self.aud, self.vm = make_user("aud", "Auditor"), make_user("vm", "Vendor Manager")
        self.sup = make_user("sup", "Support Staff", employee_id="E-100", department=self.ops, first_name="Sam", last_name="Support")
        self.req = make_user("req", "Requester", department=self.field)
        self.req2 = make_user("req2", "Requester", department=self.fin)
        self.v1 = make_user("v1", "Vendor User", vendor=self.acme)

    def login(self, name):
        self.client.login(username=name, password=PW)

    def ticket(self, requester=None, title="Posting fails", priority=P.MEDIUM, category=None, **kw):
        requester = requester or self.req
        return tservices.create_ticket(actor=requester, requester=requester, title=title, description="Error 500",
                                       category=category or software(), priority=priority, **kw)

    def assign(self, t, assignee=None, vendor=None):
        tservices.assign_ticket(ticket=t, actor=self.tm, assignee=assignee, vendor=vendor)
        t.refresh_from_db()
        return t

    def status(self, t, new, **kw):
        if new in (S.RESOLVED,):
            kw.setdefault("resolution", "Fixed")
        if new == S.REOPENED:
            kw.setdefault("reason", "Came back")
        tservices.change_status(ticket=t, actor=self.tm, new_status=new, **kw)
        t.refresh_from_db()
        return t

    def stamp(self, t, created, resolved=None, closed=None):
        Ticket.objects.filter(pk=t.pk).update(created_at=created, resolved_at=resolved, closed_at=closed)
        t.refresh_from_db()
        return t

    def filters(self, **kw):
        kw.setdefault("date_from", timezone.localdate() - timedelta(days=29))
        kw.setdefault("date_to", timezone.localdate())
        return ReportFilters(**kw)

    def section(self, result, key):
        return next(s for s in result.sections if s.key == key)

    def summary(self, result):
        return {label: value for label, value, _ in result.summary}

    def get(self, key, **params):
        return self.client.get(reverse("reports:detail", args=[key]), params)


# ===================================================================== permissions & roles
class RolePermissionTests(World):
    def perms(self, role):
        return set(Group.objects.get(name=role).permissions.filter(content_type__app_label="reports")
                   .values_list("codename", flat=True))

    def test_role_matrix(self):
        full = {"view_ticket_reports", "view_vendor_reports", "view_sla_reports", "export_reports"}
        for role in ("System Administrator", "Ticket Manager", "Auditor"):
            self.assertEqual(self.perms(role), full, role)
        self.assertEqual(self.perms("Vendor Manager"), {"view_vendor_reports", "export_reports"})
        for role in ("Support Staff", "Requester", "Vendor User"):
            self.assertEqual(self.perms(role), set(), role)

    def test_report_model_has_no_table_and_export_action_exists(self):
        self.assertNotIn("reports_report", connection.introspection.table_names())
        self.assertEqual(AuditAction.EXPORT, "export")

    def test_available_reports_per_role(self):
        self.assertEqual([r.key for r in services.available_reports(self.tm)], list(services.REPORTS))
        self.assertEqual([r.key for r in services.available_reports(self.vm)], ["vendors"])
        for user in (self.sup, self.req, self.v1):
            self.assertEqual(services.available_reports(user), [])

    def test_vendor_users_never_get_reports_even_with_permissions(self):
        self.v1.groups.add(custom_role("Odd", "reports.view_ticket_reports", "reports.export_reports"))
        self.v1 = User.objects.get(pk=self.v1.pk)
        self.assertEqual(services.available_reports(self.v1), [])
        self.login("v1")
        self.assertEqual(self.get("tickets").status_code, 403)
        self.assertEqual(self.client.get(reverse("reports:index")).status_code, 403)
        self.assertNotIn(reverse("reports:index"), self.client.get(reverse("dashboard:home")).content.decode())


class AccessTests(World):
    def test_anonymous_redirects_to_login(self):
        for url in (reverse("reports:index"), reverse("reports:detail", args=["tickets"])):
            r = self.client.get(url)
            self.assertEqual(r.status_code, 302)
            self.assertIn(reverse("accounts:login"), r["Location"])

    def test_index(self):
        expectations = {"tm": 200, "adm": 200, "aud": 200, "vm": 200, "sup": 403, "req": 403, "v1": 403}
        for name, code in expectations.items():
            self.login(name)
            self.assertEqual(self.client.get(reverse("reports:index")).status_code, code, name)
        self.login("vm")
        html = self.client.get(reverse("reports:index")).content.decode()
        self.assertIn(reverse("reports:detail", args=["vendors"]), html)
        self.assertNotIn(reverse("reports:detail", args=["tickets"]), html)

    def test_report_matrix(self):
        for name in ("tm", "adm", "aud"):
            self.login(name)
            for key in services.REPORTS:
                self.assertEqual(self.get(key).status_code, 200, (name, key))
        self.login("vm")
        for key in services.REPORTS:
            self.assertEqual(self.get(key).status_code, 200 if key == "vendors" else 403, key)
        for name in ("sup", "req"):
            self.login(name)
            for key in services.REPORTS:
                self.assertEqual(self.get(key).status_code, 403, (name, key))

    def test_unknown_report_and_format(self):
        self.login("tm")
        self.assertEqual(self.get("payroll").status_code, 404)
        self.assertEqual(self.get("tickets", export="csv").status_code, 404)

    def test_export_needs_export_permission(self):
        viewer = make_user("viewer")
        viewer.groups.add(custom_role("Report viewer", "reports.view_ticket_reports", "tickets.view_ticket",
                                      "tickets.view_all_tickets"))
        self.login("viewer")
        self.assertEqual(self.get("tickets").status_code, 200)
        self.assertNotContains(self.get("tickets"), "export=xlsx")
        self.assertEqual(self.get("tickets", export="xlsx").status_code, 403)
        self.assertEqual(self.get("tickets", export="pdf").status_code, 403)
        self.assertFalse(AuditLog.objects.filter(action=AuditAction.EXPORT).exists())

    def test_only_get_allowed(self):
        self.login("tm")
        self.assertEqual(self.client.post(reverse("reports:detail", args=["tickets"])).status_code, 405)
        self.assertEqual(self.client.post(reverse("reports:index")).status_code, 405)

    def test_sidebar_entry(self):
        for name, shown in {"tm": True, "aud": True, "vm": True, "adm": True, "sup": False, "req": False, "v1": False}.items():
            self.login(name)
            html = self.client.get(reverse("dashboard:home")).content.decode()
            self.assertEqual(reverse("reports:index") in html, shown, name)


# ===================================================================== report services
class TicketReportTests(World):
    def test_counts_breakdowns_and_resolution_time(self):
        now = timezone.now()
        a = self.ticket(title="A", priority=P.HIGH)
        b = self.ticket(title="B", priority=P.HIGH)
        c = self.ticket(title="C", priority=P.LOW)
        d = self.ticket(title="D", priority=P.CRITICAL)
        self.status(a, S.RESOLVED)
        self.status(b, S.RESOLVED)
        self.status(b, S.CLOSED)
        self.status(c, S.PENDING)
        self.stamp(a, now - timedelta(hours=10), now - timedelta(hours=6))   # 4 h
        self.stamp(b, now - timedelta(hours=10), now - timedelta(hours=2), now - timedelta(hours=1))  # 8 h
        result = services.ticket_report(self.tm, self.filters())
        summary = self.summary(result)
        self.assertEqual((summary["Tickets"], summary["Unresolved"], summary["Resolved / closed"]), (4, 2, 2))
        self.assertEqual(summary["Avg. resolution time"], 6.0)
        self.assertEqual(summary["Reopened"], 0)
        self.assertIn("SLA breaches", summary)
        by_status = {row[0]: row[1] for row in self.section(result, "status").rows}
        self.assertEqual((by_status["New"], by_status["Pending"], by_status["Resolved"], by_status["Closed"]), (1, 1, 1, 1))
        self.assertEqual(self.section(result, "status").totals, ["Total", 4, 100])
        prio = {row[0]: row[1:] for row in self.section(result, "priority").rows}
        self.assertEqual(prio["High"], [2, 0, 2, 6.0])
        self.assertEqual(prio["Critical"], [1, 1, 0, None])
        self.assertEqual(list(prio), ["Critical", "High", "Medium", "Low"])
        self.assertEqual(self.section(result, "category").rows, [["Software issue", 4, 2, 2, 6.0]])
        rows = self.section(result, "tickets").rows
        self.assertEqual([r[0][0] for r in rows], [d.number, c.number, b.number, a.number])
        self.assertEqual(rows[-1][11], 4.0)
        self.assertEqual(result.chart["type"], "doughnut")
        self.assertEqual(sum(result.chart["datasets"][0]["data"]), 4)

    def test_date_range(self):
        old = self.ticket(title="Old")
        self.stamp(old, timezone.now() - timedelta(days=60))
        self.ticket(title="New")
        titles = [r[1] for r in self.section(services.ticket_report(self.tm, self.filters()), "tickets").rows]
        self.assertEqual(titles, ["New"])
        f = self.filters(date_from=timezone.localdate() - timedelta(days=90))
        self.assertEqual(len(self.section(services.ticket_report(self.tm, f), "tickets").rows), 2)
        f = self.filters(date_from=timezone.localdate() - timedelta(days=90), date_to=timezone.localdate() - timedelta(days=30))
        self.assertEqual([r[1] for r in self.section(services.ticket_report(self.tm, f), "tickets").rows], ["Old"])

    def test_default_range_is_last_30_days(self):
        start, end = services.default_range(date(2030, 3, 31))
        self.assertEqual((start, end), (date(2030, 3, 2), date(2030, 3, 31)))

    def test_dimension_filters(self):
        hardware = Category.objects.filter(parent__isnull=True).exclude(pk=software().pk).first()
        self.ticket(title="Field", requester=self.req)
        self.ticket(title="Fin", requester=self.req2, priority=P.HIGH, category=hardware)
        t = self.assign(self.ticket(title="Vendor", requester=self.req2), vendor=self.acme)

        def titles(**kw):
            return sorted(r[1] for r in self.section(services.ticket_report(self.tm, self.filters(**kw)), "tickets").rows)
        self.assertEqual(titles(department=self.ops), ["Field"])  # includes the sub-department "Field Team"
        self.assertEqual(titles(department=self.field), ["Field"])
        self.assertEqual(titles(department=self.fin), ["Fin", "Vendor"])
        self.assertEqual(titles(category=hardware), ["Fin"])
        self.assertEqual(titles(priority=P.HIGH), ["Fin"])
        self.assertEqual(titles(vendor=self.acme), [t.title])
        self.assertEqual(services.department_ids(self.ops), {self.ops.pk, self.field.pk})

    def test_report_respects_ticket_visibility(self):
        self.ticket(title="Mine", requester=self.req)
        self.ticket(title="Other", requester=self.req2)
        self.req.groups.add(custom_role("Requester reports", "reports.view_ticket_reports"))
        req = User.objects.get(pk=self.req.pk)
        rows = self.section(services.ticket_report(req, self.filters()), "tickets").rows
        self.assertEqual([r[1] for r in rows], ["Mine"])
        self.assertNotIn("SLA breaches", self.summary(services.ticket_report(req, self.filters())))
        self.assertEqual(len(services.ticket_report(req, self.filters()).sections[-1].columns), 12)  # no SLA column

    def test_reopened_counted(self):
        t = self.status(self.ticket(), S.RESOLVED)
        self.status(t, S.REOPENED)
        result = services.ticket_report(self.tm, self.filters())
        self.assertEqual(self.summary(result)["Reopened"], 1)
        self.assertEqual(services.reopened_ids([t.pk]), {t.pk})

    def test_truncation_note(self):
        for i in range(4):
            self.ticket(title=f"T{i}")
        with mock.patch.object(services, "MAX_ROWS", 3):
            section = self.section(services.ticket_report(self.tm, self.filters()), "tickets")
        self.assertEqual(len(section.rows), 3)
        self.assertIn("newest 3 tickets", section.note)

    def test_helpers(self):
        self.assertIsNone(services.average([None, None]))
        self.assertEqual(services.average([1, 2, None]), 1.5)
        self.assertIsNone(services.percent(1, 0))
        self.assertEqual(services.percent(1, 3), 33)
        self.assertEqual(services.describe_filters(ReportFilters()), ["All tickets you may see"])
        lines = services.describe_filters(self.filters(department=self.ops, priority=P.HIGH, vendor=self.acme))
        self.assertTrue(lines[0].startswith("Created: "))
        self.assertIn("Priority: High", lines)
        self.assertIn("Vendor: Acme Software", lines)


class VendorReportTests(World):
    def test_vendor_rows(self):
        now = timezone.now()
        a1 = self.assign(self.ticket(title="a1"), vendor=self.acme)
        a2 = self.assign(self.ticket(title="a2"), vendor=self.acme)
        self.assign(self.ticket(title="b1"), vendor=self.beta)
        self.ticket(title="no vendor")
        self.status(a1, S.RESOLVED)
        self.stamp(a1, now - timedelta(hours=5), now - timedelta(hours=1))
        self.status(a2, S.RESOLVED)
        self.status(a2, S.REOPENED)
        TicketSLA.objects.filter(ticket=a1).update(resolution_met_at=now)
        TicketSLA.objects.filter(ticket=a2).update(resolution_breached=True, resolution_breached_at=now)
        iservices.declare_incident(actor=self.tm, title="Outage", description="Down", vendor=self.acme)
        result = services.vendor_report(self.tm, self.filters())
        section = self.section(result, "vendors")
        labels = [c.label for c in section.columns]
        rows = {r[0]: dict(zip(labels, r)) for r in section.rows}
        self.assertEqual(list(rows), ["Acme Software", "Beta Systems"])
        acme = rows["Acme Software"]
        self.assertEqual((acme["Tickets"], acme["Unresolved"], acme["Resolved / closed"]), (2, 1, 1))
        self.assertEqual((acme["Resolution rate"], acme["Avg. resolution"], acme["Reopened"]), (50, 4.0, 1))
        self.assertEqual((acme["SLA met"], acme["SLA breaches"], acme["Incidents"]), (50, 1, 1))
        self.assertEqual(rows["Beta Systems"]["Incidents"], 0)
        self.assertEqual(section.totals[2], 3)
        self.assertEqual(self.summary(result)["Vendors with tickets"], 2)
        self.assertEqual(result.chart["labels"], ["Acme Software", "Beta Systems"])

    def test_selected_vendor_without_tickets_still_listed(self):
        result = services.vendor_report(self.tm, self.filters(vendor=self.beta))
        self.assertEqual(self.section(result, "vendors").rows[0][:3], ["Beta Systems", "Active", 0])

    def test_vendor_manager_without_incident_access_has_no_incident_column(self):
        self.assign(self.ticket(), vendor=self.acme)
        labels = [c.label for c in self.section(services.vendor_report(self.vm, self.filters()), "vendors").columns]
        self.assertEqual("Incidents" in labels, self.vm.has_perm("incidents.view_incident"))


class SLAReportTests(World):
    def test_compliance(self):
        now = timezone.now()
        crit_ok = self.ticket(title="c1", priority=P.CRITICAL)
        crit_bad = self.ticket(title="c2", priority=P.CRITICAL)
        low_open = self.ticket(title="l1", priority=P.LOW)
        TicketSLA.objects.filter(ticket=crit_ok).update(responded_at=now, resolution_met_at=now)
        TicketSLA.objects.filter(ticket=crit_bad).update(responded_at=now, response_breached=True, response_breached_at=now,
                                                         resolution_breached=True, resolution_breached_at=now)
        TicketSLA.objects.filter(ticket=low_open).update(response_breached=True, response_breached_at=now)
        result = services.sla_report(self.tm, self.filters())
        rows = {r[0]: r[1:] for r in self.section(result, "priority").rows}
        # tickets, resp ok, resp missed, resp %, res ok, res missed, res %, open & breached
        self.assertEqual(rows["Critical"], [2, 1, 1, 50, 1, 1, 50, 1])
        self.assertEqual(rows["Low"], [1, 0, 1, 0, 0, 0, None, 1])
        self.assertEqual(rows["Medium"], [0, 0, 0, None, 0, 0, None, 0])
        self.assertEqual(self.section(result, "priority").totals, ["All", 3, 1, 2, 33, 1, 1, 50, 2])
        summary = self.summary(result)
        self.assertEqual((summary["Response met"], summary["Resolution met"], summary["Missed targets"]), (33, 50, 3))
        self.assertEqual(self.section(result, "vendor").rows[0][0], "(no vendor)")
        self.assertTrue(result.chart["percent"])

    def test_tickets_without_sla_are_ignored(self):
        t = self.ticket()
        TicketSLA.objects.filter(ticket=t).delete()
        self.assertEqual(self.summary(services.sla_report(self.tm, self.filters()))["Tickets with SLA"], 0)


class EmployeeAndDepartmentReportTests(World):
    def test_employee_rows(self):
        a = self.assign(self.ticket(title="x"), assignee=self.sup)
        self.assign(self.ticket(title="y"), assignee=self.sup)
        self.ticket(title="z")
        self.status(a, S.RESOLVED)
        result = services.employee_report(self.tm, self.filters())
        rows = self.section(result, "employees").rows
        self.assertEqual(rows[0][:7], ["Sam Support", "E-100", "Operations", 2, 1, 1, rows[0][6]])
        self.assertEqual(rows[-1][:4], ["(unassigned)", "", "", 1])
        self.assertEqual(self.summary(result), {"Employees with tickets": 1, "Assigned tickets": 2, "Unassigned tickets": 1})
        self.assertTrue(result.chart["stacked"])

    def test_department_rows(self):
        self.ticket(requester=self.req, priority=P.CRITICAL)
        self.ticket(requester=self.req)
        self.ticket(requester=self.req2)
        self.ticket(requester=self.tm)
        result = services.department_report(self.tm, self.filters())
        rows = self.section(result, "departments").rows
        self.assertEqual([r[0] for r in rows], [self.field.full_path, "Finance", "(no department)"])
        self.assertEqual(rows[0][1:5], [2, 2, 0, 1])
        self.assertEqual(self.section(result, "departments").totals[1], 4)
        self.assertEqual(self.summary(result)["Departments"], 2)


class PeriodReportTests(World):
    def test_monthly_buckets(self):
        jan = self.stamp(self.ticket(title="jan"), aware(2024, 1, 15))
        feb = self.status(self.ticket(title="feb"), S.RESOLVED)
        self.stamp(feb, aware(2024, 2, 1), aware(2024, 3, 2, 10), aware(2024, 3, 5))
        self.stamp(self.ticket(title="2023"), aware(2023, 12, 31))
        TicketSLA.objects.filter(ticket=jan).update(resolution_breached=True, resolution_breached_at=aware(2024, 1, 20))
        result = services.period_report(self.tm, ReportFilters(year=2024, mode="monthly"))
        rows = self.section(result, "periods").rows
        self.assertEqual(len(rows), 12)
        self.assertEqual(rows[0], ["Jan 2024", 1, 0, 0, None, 1])
        self.assertEqual(rows[1][:4], ["Feb 2024", 1, 0, 0])
        self.assertEqual(rows[2][:5], ["Mar 2024", 0, 1, 1, 720.0])
        self.assertEqual(self.section(result, "periods").totals, ["Total", 2, 1, 1, 720.0, 1])
        self.assertEqual(result.title, "Monthly report")
        self.assertEqual(result.filters[0], "Year 2024")

    def test_yearly(self):
        self.stamp(self.ticket(), aware(timezone.localdate().year - 2, 6, 1))
        self.ticket()
        result = services.period_report(self.tm, ReportFilters(mode="yearly"))
        rows = self.section(result, "periods").rows
        this_year = timezone.localdate().year
        self.assertEqual([r[0] for r in rows], [str(y) for y in range(this_year - 2, this_year + 1)])
        self.assertEqual([r[1] for r in rows], [1, 0, 1])

    def test_yearly_is_limited_to_ten_years(self):
        self.stamp(self.ticket(), aware(timezone.localdate().year - 25, 1, 5))
        rows = self.section(services.period_report(self.tm, ReportFilters(mode="yearly")), "periods").rows
        self.assertEqual(len(rows), services.YEARS_BACK)


# ===================================================================== form
class FilterFormTests(World):
    def form(self, data, user=None, fields=services.REPORTS["tickets"].filters):
        return ReportFilterForm(data, user=user or self.tm, fields=fields)

    def test_defaults_and_validation(self):
        f = self.form({})
        self.assertTrue(f.is_valid(), f.errors)
        self.assertEqual(f.cleaned_data["date_to"], timezone.localdate())
        f = self.form({"date_from": "2030-03-10", "date_to": "2030-03-01"})
        self.assertFalse(f.is_valid())
        self.assertIn("on or after", str(f.errors["date_to"]))
        f = self.form({"date_from": "2020-01-01", "date_to": "2026-01-01"})
        self.assertIn("five years", str(f.errors["date_to"]))
        self.assertFalse(self.form({"department": "99999"}).is_valid())
        self.assertFalse(self.form({"priority": "urgent"}).is_valid())

    def test_fields_per_report(self):
        self.assertEqual(set(self.form({}, fields=services.REPORTS["periods"].filters).fields),
                         {"mode", "year", "department", "category", "subcategory", "priority", "vendor"})
        self.assertNotIn("department", self.form({}, fields=services.REPORTS["vendors"].filters).fields)

    def test_vendor_filter_hidden_without_vendor_access(self):
        viewer = make_user("viewer")
        viewer.groups.add(custom_role("Viewer", "reports.view_ticket_reports"))
        self.assertNotIn("vendor", self.form({}, user=User.objects.get(pk=viewer.pk)).fields)
        self.assertIn("vendor", self.form({}).fields)

    def test_invalid_filters_on_page_and_export(self):
        self.login("tm")
        r = self.get("tickets", date_from="2030-03-10", date_to="2030-03-01")
        self.assertEqual(r.status_code, 200)
        self.assertIsNone(r.context["result"])
        self.assertContains(r, "on or after")
        self.assertEqual(self.get("tickets", date_from="2030-03-10", date_to="2030-03-01", export="xlsx").status_code, 404)


# ===================================================================== pages
class ReportPageTests(World):
    def test_ticket_report_page(self):
        t = self.ticket(title="<script>alert(1)</script>")
        self.login("tm")
        r = self.get("tickets")
        self.assertEqual(r.status_code, 200)
        html = r.content.decode()
        self.assertIn(reverse("tickets:ticket_detail", args=[t.pk]), html)
        self.assertNotIn("<script>alert(1)</script>", html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html)
        self.assertIn('id="report-chart"', html)
        self.assertIn("js/charts.js", html)
        self.assertIn("vendor/chartjs/chart.umd.js", html)
        self.assertIn("export=xlsx", html)
        self.assertIn("export=pdf", html)

    def test_pagination_and_export_links_keep_filters(self):
        for i in range(30):
            self.ticket(title=f"T{i:02d}")
        self.login("tm")
        r = self.get("tickets", priority=P.MEDIUM)
        item = next(i for i in r.context["sections"] if i["section"].key == "tickets")
        self.assertEqual((len(item["rows"]), item["page_obj"].paginator.count), (25, 30))
        self.assertIn("priority=medium", r.context["export_base"])
        self.assertTrue(r.context["export_base"].endswith("&export="))
        r2 = self.get("tickets", priority=P.MEDIUM, page=2)
        item = next(i for i in r2.context["sections"] if i["section"].key == "tickets")
        self.assertEqual(len(item["rows"]), 5)
        self.assertNotIn("page=", r2.context["querystring"])

    def test_every_report_page_renders_with_data(self):
        t = self.assign(self.ticket(), assignee=self.sup, vendor=self.acme)
        self.status(t, S.RESOLVED)
        self.login("adm")
        for key in services.REPORTS:
            r = self.get(key)
            self.assertEqual(r.status_code, 200, key)
            self.assertIsNotNone(r.context["result"], key)
        self.assertContains(self.get("periods", mode="yearly"), "Yearly report")

    def test_empty_report(self):
        self.login("tm")
        self.assertContains(self.get("vendors"), "No data for the selected filters.")


# ===================================================================== exports
class ExportTests(World):
    def load_xlsx(self, response):
        from openpyxl import load_workbook
        return load_workbook(io.BytesIO(response.content))

    def test_excel_export(self):
        now = timezone.now()
        t = self.status(self.ticket(title="=HYPERLINK(\"http://x\")"), S.RESOLVED)
        self.stamp(t, now - timedelta(hours=3), now)
        self.login("tm")
        r = self.get("tickets", export="xlsx")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        self.assertRegex(r["Content-Disposition"], r'^attachment; filename="ticket_report_\d{8}_\d{4}\.xlsx"$')
        self.assertEqual(r["X-Content-Type-Options"], "nosniff")
        self.assertEqual(r["Cache-Control"], "no-store")
        wb = self.load_xlsx(r)
        self.assertEqual(wb.sheetnames, ["Summary", "By status", "By priority", "By category", "Tickets"])
        # layout of 22 Dec 2026 (POST_PHASE_10 section 60): letterhead and title first, headings in row 5
        self.assertEqual(wb["Summary"]["B2"].value, "Titas Gas Ticketing System")
        self.assertEqual(wb["Summary"]["A4"].value, "Ticket report")
        sheet = wb["Tickets"]
        self.assertEqual(sheet["A2"].value, "Ticket report: Tickets")
        self.assertEqual(sheet["A5"].value, "Ticket")
        self.assertEqual(sheet["A6"].value, t.number)
        self.assertEqual(sheet["B6"].value, "'=HYPERLINK(\"http://x\")")  # formula injection neutralised
        self.assertAlmostEqual(sheet["L6"].value, 3.0, places=1)
        self.assertIsInstance(sheet["J6"].value, datetime)
        self.assertEqual(wb["By status"]["B5"].value, "Tickets")

    def test_pdf_export(self):
        self.ticket(title="Printer & <scanner>")
        self.login("tm")
        r = self.get("tickets", export="pdf")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r["Content-Type"], "application/pdf")
        self.assertTrue(r.content.startswith(b"%PDF"))
        self.assertIn(b"%%EOF", r.content[-64:])
        self.assertRegex(r["Content-Disposition"], r'filename="ticket_report_\d{8}_\d{4}\.pdf"')

    def test_all_reports_export_in_both_formats(self):
        t = self.assign(self.ticket(), assignee=self.sup, vendor=self.acme)
        self.status(t, S.RESOLVED)
        self.login("aud")
        for key in services.REPORTS:
            for fmt in ("xlsx", "pdf"):
                r = self.get(key, export=fmt)
                self.assertEqual(r.status_code, 200, (key, fmt))
        self.assertEqual(AuditLog.objects.filter(action=AuditAction.EXPORT, actor=self.aud).count(), 12)

    def test_export_is_audited(self):
        self.login("vm")
        self.get("vendors", export="pdf", vendor=self.acme.pk)
        log = AuditLog.objects.get(action=AuditAction.EXPORT)
        self.assertEqual((log.actor, log.object_repr), (self.vm, "Vendor performance report (PDF)"))
        self.assertEqual(log.changes["format"], [None, "PDF"])
        self.assertIn("Vendor: Acme Software", log.changes["filters"][1])

    def test_pdf_row_cap(self):
        for i in range(5):
            self.ticket(title=f"T{i}")
        result = services.ticket_report(self.tm, self.filters())
        with mock.patch.object(exporters, "PDF_MAX_ROWS", 2):
            self.assertTrue(exporters.to_pdf(result).startswith(b"%PDF"))

    def test_cell_helpers(self):
        for bad in ("=1+1", "+1", "-2", "@SUM", "\tx", "\rx"):
            self.assertTrue(exporters.safe_text(bad).startswith("'"), bad)
        self.assertEqual(exporters.safe_text("Normal"), "Normal")
        self.assertEqual(exporters.plain(5, "int"), 5)
        self.assertIsNone(exporters.plain(None, "hours"))
        self.assertEqual(exporters.plain(("TKT-1", 1), "link"), "TKT-1")
        self.assertEqual(exporters.display(None, "pct"), "—")
        self.assertEqual(exporters.display(4.25, "hours"), "4.2 h")
        self.assertEqual(exporters.display(1234, "int"), "1,234")
        self.assertEqual(exporters.display(50, "pct"), "50%")
        used = set()
        self.assertEqual(exporters._sheet_title("A/B: [x]", used), "A B   x")
        self.assertEqual(exporters._sheet_title("A/B: [x]", used), "A B   x 2")


# ===================================================================== dashboard
class DashboardTests(World):
    def test_counts_for_manager(self):
        a, b, c, d = (self.ticket(title=x) for x in "abcd")
        self.status(b, S.PENDING)
        self.status(c, S.RESOLVED)
        self.status(d, S.RESOLVED)
        self.status(d, S.CLOSED)
        counts = dash.dashboard(self.tm)["counts"]
        self.assertEqual((counts["total"], counts["open"], counts["pending"], counts["resolved"]), (4, 1, 1, 2))
        self.login("tm")
        r = self.client.get(reverse("dashboard:home"))
        self.assertContains(r, "Total tickets")
        self.assertContains(r, "Overdue (SLA)")
        self.assertContains(r, "SLA compliance")
        self.assertContains(r, "Vendor-wise tickets")
        self.assertContains(r, "Recent activity")
        self.assertContains(r, 'id="trend-chart"')
        self.assertNotContains(r, "Development roadmap")  # removed from the dashboard (Dec 2026)
        self.assertNotIn("roadmap", r.context)

    def test_requester_sees_only_own_figures(self):
        self.ticket(requester=self.req)
        self.ticket(requester=self.req2)
        data = dash.dashboard(self.req)
        self.assertEqual(data["counts"]["total"], 1)
        for key in ("sla", "vendors", "incidents", "unassigned", "my_open"):
            self.assertNotIn(key, data, key)
        self.login("req")
        r = self.client.get(reverse("dashboard:home"))
        self.assertNotContains(r, "Overdue (SLA)")
        self.assertNotContains(r, "Vendor-wise tickets")
        self.assertNotContains(r, reverse("reports:index"))

    def test_vendor_user_dashboard(self):
        self.assign(self.ticket(title="acme"), vendor=self.acme)
        self.assign(self.ticket(title="beta"), vendor=self.beta)
        self.ticket(title="none")
        data = dash.dashboard(self.v1)
        self.assertEqual(data["counts"]["total"], 1)
        self.assertTrue(data["is_vendor_user"])
        self.assertNotIn("vendors", data)
        self.assertNotIn("unassigned", data)
        self.assertEqual([h.ticket.title for h in data["recent"]][0], "acme")
        self.login("v1")
        r = self.client.get(reverse("dashboard:home"))
        self.assertContains(r, "assigned to your organisation")
        self.assertNotContains(r, "beta")

    def test_overdue_and_compliance(self):
        now = timezone.now()
        late = self.ticket(title="late", priority=P.CRITICAL)
        done = self.status(self.ticket(title="done"), S.RESOLVED)
        # started long ago, so its targets have passed: the dashboard uses the exact calculation of the SLA overview, not
        # the stored due dates alone (owner decision, 26 Dec 2026)
        TicketSLA.objects.filter(ticket=late).update(start_at=now - timedelta(days=30), resolution_due_at=now - timedelta(minutes=5),
                                                     response_due_at=now - timedelta(minutes=5))
        TicketSLA.objects.filter(ticket=done).update(responded_at=now, resolution_met_at=now)
        sla = dash.dashboard(self.tm)["sla"]
        self.assertEqual(sla["overdue"], 1)
        self.assertEqual((sla["resolution_pct"], sla["response_pct"]), (100, 100))
        # Support Staff see SLA figures but not the SLA overview page: the card links to the ticket list instead.
        self.login("sup")
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertIn("Overdue (SLA)", html)
        self.assertNotIn(reverse("sla:overview"), html)

    def test_vendor_figures(self):
        a = self.assign(self.ticket(), vendor=self.acme)
        self.assign(self.ticket(), vendor=self.acme)
        self.assign(self.ticket(), vendor=self.beta)
        self.status(a, S.RESOLVED)
        rows = dash.dashboard(self.tm)["vendors"]
        self.assertEqual([(r["name"], r["total"], r["unresolved"], r["pct"]) for r in rows],
                         [("Acme Software", 2, 1, 50), ("Beta Systems", 1, 1, 0)])

    def test_recent_activity_hides_gated_history(self):
        t = self.ticket(requester=self.req)
        tservices.record_history(t, None, "sla", "", "Resolution target breached")
        self.assertIn("sla", [h.field for h in dash.dashboard(self.tm)["recent"]])
        self.assertNotIn("sla", [h.field for h in dash.dashboard(self.req)["recent"]])
        self.assertLessEqual(len(dash.dashboard(self.tm)["recent"]), dash.RECENT_LIMIT)

    def test_trend_and_priority(self):
        self.ticket(priority=P.HIGH)
        t = self.status(self.ticket(priority=P.HIGH), S.RESOLVED)
        old = self.ticket()
        self.stamp(old, timezone.now() - timedelta(days=45))
        data = dash.dashboard(self.tm)
        chart = data["trend_chart"]
        self.assertEqual(len(chart["labels"]), dash.TREND_DAYS)
        self.assertEqual(chart["datasets"][0]["data"][-1], 2)
        self.assertEqual(chart["datasets"][1]["data"][-1], 1)
        self.assertEqual(sum(chart["datasets"][0]["data"]), 2)
        self.assertEqual(dict((label, n) for _, label, n in data["priority_rows"])["High"], 1)
        self.assertEqual(t.status, S.RESOLVED)

    def test_incidents_and_work_chips(self):
        iservices.declare_incident(actor=self.tm, title="Outage", description="Down", severity="sev1")
        self.ticket()
        data = dash.dashboard(self.tm)
        self.assertEqual(data["incidents"]["total"], 1)
        self.assertEqual(data["unassigned"], 1)
        self.assertEqual(data["my_open"], 0)
        self.login("tm")
        self.assertContains(self.client.get(reverse("dashboard:home")), "Active incidents")

    def test_empty_dashboard(self):
        self.login("req")
        r = self.client.get(reverse("dashboard:home"))
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "No tickets yet.")
        self.assertContains(r, "No activity yet.")

    def test_user_without_ticket_access(self):
        make_user("nobody")
        self.login("nobody")
        r = self.client.get(reverse("dashboard:home"))
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, "Total tickets")
        self.assertNotContains(r, "chart.umd.js")
        self.assertNotContains(r, "Development roadmap")  # Phase 10: administrators only


class EndToEndTests(World):
    def test_manager_flow(self):
        t = self.assign(self.ticket(title="Report me", requester=self.req), assignee=self.sup, vendor=self.acme)
        self.status(t, S.RESOLVED)
        self.login("tm")
        self.assertContains(self.client.get(reverse("dashboard:home")), reverse("reports:index"))
        self.assertContains(self.client.get(reverse("reports:index")), "Vendor performance")
        r = self.get("employees", department=self.ops.pk)
        self.assertContains(r, "Sam Support")
        self.assertIn(f"department={self.ops.pk}", r.context["export_base"])
        x = self.get("employees", department=self.ops.pk, export="xlsx")
        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(x.content))
        self.assertEqual(wb["Assignees"]["A6"].value, "Sam Support")
        self.assertIn(("Requester department", "Operations (incl. sub-departments)"), detail_pairs(wb))
        self.assertEqual(TicketHistory.objects.filter(ticket=t).count() > 0, True)
