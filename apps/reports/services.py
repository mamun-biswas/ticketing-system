"""Report builders (Phase 9).

Every report starts from `tickets.services.visible_tickets(user)`, so a report never shows a ticket
the user could not open. Numbers are computed with the ORM plus plain Python (portable between
SQLite and PostgreSQL; no database-specific date or duration SQL).

A builder returns a `ReportResult` (title, filter description, summary figures, sections = tables,
optional chart). The same result feeds the web page, the Excel export and the PDF export.
"""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import date

from django.utils import timezone

from apps.incidents import services as incident_services
from apps.sla.models import TicketSLA
from apps.tickets import services as ticket_services

from .base import (_end, _group_stats, _start, ALL_TICKETS, average, base_tickets, can_see_sla, Column, default_range,
                   department_ids, describe_filters, DONE, MAX_RANGE_DAYS, P, percent, period_tickets,
                   PRIORITY_ORDER, reopened_ids, ReportFilters, ReportResult, resolution_hours, S, Section,
                   sla_breached, sla_map, STATUS_COLORS, STATUS_FILTER_CHOICES, status_values, UNRESOLVED)

# Result objects, filters and shared helpers are in base.py (audit ARCH-004) and re-exported here.
REEXPORTED = (_end, _group_stats, _start, ALL_TICKETS, average, base_tickets, can_see_sla, Column, default_range, department_ids, describe_filters, DONE, MAX_RANGE_DAYS, P, percent, period_tickets, PRIORITY_ORDER, reopened_ids, ReportFilters, ReportResult, resolution_hours, S, Section, sla_breached, sla_map, STATUS_COLORS, STATUS_FILTER_CHOICES, status_values, UNRESOLVED)
MAX_ROWS = 10_000          # ticket rows kept in one report (page and Excel)
PDF_MAX_ROWS = 2_000       # ticket rows written to a PDF (larger PDFs are slow and unreadable)
YEARS_BACK = 10            # yearly report covers at most this many years


def _load(qs):
    tickets = list(qs.order_by("-created_at", "-id")[: MAX_ROWS + 1])
    truncated = len(tickets) > MAX_ROWS
    return tickets[:MAX_ROWS], truncated


def _truncation_note(truncated):
    return f"Only the newest {MAX_ROWS:,} tickets are included. Narrow the filters to see all." if truncated else ""


# ------------------------------------------------------------------ ticket report
def ticket_report(user, f: ReportFilters) -> ReportResult:
    tickets, truncated = _load(period_tickets(user, f))
    ids = [t.pk for t in tickets]
    show_sla = can_see_sla(user)
    sla = sla_map(ids) if show_sla else {}
    reopened = reopened_ids(ids)
    stats = _group_stats(tickets, sla, reopened, show_sla)

    title = "Ticket report" + (f" - {dict(STATUS_FILTER_CHOICES)[f.status]}" if f.status else "")
    result = ReportResult("tickets", title, describe_filters(f))
    result.summary = [("Tickets", stats["total"], "int"), ("Unresolved", stats["unresolved"], "int"),
                      ("Resolved / closed", stats["resolved"], "int"), ("Avg. resolution time", stats["avg"], "hours"),
                      ("Reopened", stats["reopened"], "int")]
    if show_sla:
        result.summary.append(("SLA breaches", stats["breaches"], "int"))

    by_status = Counter(t.status for t in tickets)
    shown = set(status_values(f.status))  # with a status filter only the chosen statuses are listed
    statuses = [(value, label) for value, label in S.choices if value in shown]
    result.sections.append(Section("By status", [Column("Status"), Column("Tickets", "int"), Column("Share", "pct")],
                                   [[label, by_status.get(value, 0), percent(by_status.get(value, 0), len(tickets))]
                                    for value, label in statuses],
                                   totals=["Total", len(tickets), 100 if tickets else None], key="status"))

    groups = defaultdict(list)
    for t in tickets:
        groups[t.priority].append(t)
    prio_rows = []
    for p in PRIORITY_ORDER:
        g = _group_stats(groups[p], sla, reopened, False)
        prio_rows.append([p.label, g["total"], g["unresolved"], g["resolved"], g["avg"]])
    result.sections.append(Section("By priority", [Column("Priority"), Column("Tickets", "int"), Column("Unresolved", "int"),
                                                   Column("Resolved / closed", "int"), Column("Avg. resolution", "hours")],
                                   prio_rows, key="priority"))

    cats = defaultdict(list)
    for t in tickets:
        cats[t.category.name].append(t)
    cat_rows = []
    for name in sorted(cats, key=lambda n: (-len(cats[n]), n.lower())):
        g = _group_stats(cats[name], sla, reopened, False)
        cat_rows.append([name, g["total"], g["unresolved"], g["resolved"], g["avg"]])
    result.sections.append(Section("By category", [Column("Category"), Column("Tickets", "int"), Column("Unresolved", "int"),
                                                   Column("Resolved / closed", "int"), Column("Avg. resolution", "hours")],
                                   cat_rows, key="category"))

    cols = [Column("Ticket", "link"), Column("Title"), Column("Category"), Column("Priority"), Column("Status"),
            Column("Requester"), Column("Department"), Column("Assignee"), Column("Vendor"),
            Column("Created", "datetime"), Column("Resolved", "datetime"), Column("Resolution time", "hours")]
    if show_sla:
        cols.append(Column("SLA"))
    rows = []
    for t in tickets:
        dept = t.requester.department
        row = [(t.number, t.pk), t.title, t.category.name + (f" › {t.subcategory.name}" if t.subcategory_id else ""),
               t.get_priority_display(), t.get_status_display(), t.requester.display_name, dept.name if dept else "",
               ticket_services.assignee_label(t.assignee, with_username=False) if t.assignee else "", t.vendor.name if t.vendor else "",
               t.created_at, t.resolved_at, resolution_hours(t)]
        if show_sla:
            s = sla.get(t.pk)
            row.append("" if s is None else "Breached" if sla_breached(s) else "Met" if s.resolution_met_at else "Running")
        rows.append(row)
    result.sections.append(Section("Tickets", cols, rows, note=_truncation_note(truncated), key="tickets", paginate=True))
    if len(statuses) == 1:  # one status: a single-slice chart says nothing, show the priorities instead
        result.chart = {"type": "bar", "title": "Tickets by priority", "labels": [p.label for p in PRIORITY_ORDER],
                        "datasets": [{"label": "Tickets", "data": [len(groups[p]) for p in PRIORITY_ORDER]}]}
    else:
        result.chart = {"type": "doughnut", "title": "Tickets by status", "labels": [label for _, label in statuses],
                        "datasets": [{"label": "Tickets", "data": [by_status.get(v, 0) for v, _ in statuses],
                                      "colors": [STATUS_COLORS[v] for v, _ in statuses]}]}
    return result


# ------------------------------------------------------------------ vendor performance
def vendor_report(user, f: ReportFilters) -> ReportResult:
    tickets, truncated = _load(period_tickets(user, f).filter(vendor__isnull=False))
    ids = [t.pk for t in tickets]
    show_sla = can_see_sla(user)
    sla = sla_map(ids) if show_sla else {}
    reopened = reopened_ids(ids)
    groups = defaultdict(list)
    for t in tickets:
        groups[t.vendor].append(t)

    incidents = Counter()
    if user.has_perm("incidents.view_incident"):
        iqs = incident_services.visible_incidents(user).filter(vendor__isnull=False)
        if f.date_from:
            iqs = iqs.filter(started_at__gte=_start(f.date_from))
        if f.date_to:
            iqs = iqs.filter(started_at__lt=_end(f.date_to))
        if f.vendor:
            iqs = iqs.filter(vendor=f.vendor)
        incidents = Counter(iqs.values_list("vendor_id", flat=True))
    show_inc = user.has_perm("incidents.view_incident")

    cols = [Column("Vendor"), Column("Status"), Column("Tickets", "int"), Column("Unresolved", "int"),
            Column("Resolved / closed", "int"), Column("Resolution rate", "pct"), Column("Avg. resolution", "hours"),
            Column("Reopened", "int")]
    if show_sla:
        cols += [Column("SLA met", "pct"), Column("SLA breaches", "int")]
    if show_inc:
        cols.append(Column("Incidents", "int"))
    vendors = sorted(set(groups) | ({v for v in [f.vendor] if v}), key=lambda v: v.name.lower())
    rows, chart_labels, chart_data = [], [], []
    for v in vendors:
        g = _group_stats(groups[v], sla, reopened, show_sla)
        row = [v.name, v.get_status_display(), g["total"], g["unresolved"], g["resolved"], percent(g["resolved"], g["total"]),
               g["avg"], g["reopened"]]
        if show_sla:
            row += [g["sla_pct"], g["breaches"]]
        if show_inc:
            row.append(incidents.get(v.pk, 0))
        rows.append(row)
        chart_labels.append(v.name)
        chart_data.append(g["total"])
    total = _group_stats(tickets, sla, reopened, show_sla)
    totals = ["All vendors", "", total["total"], total["unresolved"], total["resolved"], percent(total["resolved"], total["total"]),
              total["avg"], total["reopened"]]
    if show_sla:
        totals += [total["sla_pct"], total["breaches"]]
    if show_inc:
        totals.append(sum(incidents.values()))

    result = ReportResult("vendors", "Vendor performance report", describe_filters(f))
    result.summary = [("Vendors with tickets", len(groups), "int"), ("Vendor tickets", total["total"], "int"),
                      ("Resolution rate", percent(total["resolved"], total["total"]), "pct"),
                      ("Avg. resolution time", total["avg"], "hours")]
    if show_sla:
        result.summary.append(("SLA met", total["sla_pct"], "pct"))
    result.sections.append(Section("Vendors", cols, rows, totals=totals if rows else None,
                                   note=_truncation_note(truncated), key="vendors"))
    if chart_labels:
        result.chart = {"type": "bar", "title": "Tickets per vendor", "labels": chart_labels[:15],
                        "datasets": [{"label": "Tickets", "data": chart_data[:15]}]}
    return result


# ------------------------------------------------------------------ SLA compliance
def _sla_row(slas):
    responded = [s for s in slas if s.responded_at or s.response_breached]
    response_ok = sum(1 for s in responded if not s.response_breached)
    finished = [s for s in slas if s.resolution_met_at or s.resolution_breached]
    resolution_ok = sum(1 for s in finished if not s.resolution_breached)
    open_breached = sum(1 for s in slas if s.ticket.status in UNRESOLVED and sla_breached(s))
    return [len(slas), response_ok, len(responded) - response_ok, percent(response_ok, len(responded)),
            resolution_ok, len(finished) - resolution_ok, percent(resolution_ok, len(finished)), open_breached]


def sla_report(user, f: ReportFilters) -> ReportResult:
    qs = period_tickets(user, f)
    # only what `_sla_row` and the grouping read (audit LT-07, Dec 2026); same figures
    slas = list(TicketSLA.objects.filter(ticket__in=qs.values("pk")).select_related("ticket", "ticket__vendor").only(
        "responded_at", "response_breached", "resolution_met_at", "resolution_breached",
        "ticket__priority", "ticket__status", "ticket__vendor__name"))
    cols = [Column("Tickets with SLA", "int"), Column("Response met", "int"), Column("Response missed", "int"),
            Column("Response %", "pct"), Column("Resolution met", "int"), Column("Resolution missed", "int"),
            Column("Resolution %", "pct"), Column("Open & breached", "int")]
    by_prio = defaultdict(list)
    by_vendor = defaultdict(list)
    for s in slas:
        by_prio[s.ticket.priority].append(s)
        by_vendor[s.ticket.vendor.name if s.ticket.vendor_id else "(no vendor)"].append(s)
    prio_rows = [[p.label, *_sla_row(by_prio[p])] for p in PRIORITY_ORDER]
    overall = _sla_row(slas)

    result = ReportResult("sla", "SLA compliance report", describe_filters(f))
    result.summary = [("Tickets with SLA", overall[0], "int"), ("Response met", overall[3], "pct"),
                      ("Resolution met", overall[6], "pct"), ("Missed targets", overall[2] + overall[5], "int"),
                      ("Open & breached now", overall[7], "int")]
    result.sections.append(Section("By priority", [Column("Priority"), *cols], prio_rows, totals=["All", *overall], key="priority",
                                   note="Response/resolution % = targets kept out of tickets that reached that step "
                                        "(responded or breached; resolved or breached). Tickets still running count only once finished."))
    if user.has_perm("vendors.view_vendor") or user.has_perm("reports.view_vendor_reports"):
        vendor_rows = [[name, *_sla_row(by_vendor[name])] for name in sorted(by_vendor, key=str.lower)]
        result.sections.append(Section("By vendor", [Column("Vendor"), *cols], vendor_rows, key="vendor"))
    result.chart = {"type": "bar", "title": "Targets kept by priority (%)", "percent": True,
                    "labels": [p.label for p in PRIORITY_ORDER],
                    "datasets": [{"label": "Response %", "data": [r[4] for r in prio_rows]},
                                 {"label": "Resolution %", "data": [r[7] for r in prio_rows]}]}
    return result


# ------------------------------------------------------------------ employee-wise
def employee_report(user, f: ReportFilters) -> ReportResult:
    tickets, truncated = _load(period_tickets(user, f))
    ids = [t.pk for t in tickets]
    show_sla = can_see_sla(user)
    sla = sla_map(ids) if show_sla else {}
    reopened = reopened_ids(ids)
    groups = defaultdict(list)
    for t in tickets:
        groups[t.assignee].append(t)
    cols = [Column("Employee"), Column("Employee ID"), Column("Department"), Column("Assigned", "int"),
            Column("Unresolved", "int"), Column("Resolved / closed", "int"), Column("Avg. resolution", "hours"),
            Column("Reopened", "int")]
    if show_sla:
        cols += [Column("SLA met", "pct"), Column("SLA breaches", "int")]
    people = sorted((u for u in groups if u is not None), key=lambda u: (-len(groups[u]), u.display_name.lower()))
    rows = []
    for u in people + ([None] if None in groups else []):
        g = _group_stats(groups[u], sla, reopened, show_sla)
        row = [ticket_services.assignee_label(u, with_username=False) if u else "(unassigned)",
               (u.employee_id or "") if u else "",
               (u.department.name if u and u.department else f"Vendor: {u.vendor.name}" if u and u.vendor_id else ""), g["total"], g["unresolved"], g["resolved"], g["avg"], g["reopened"]]
        if show_sla:
            row += [g["sla_pct"], g["breaches"]]
        rows.append(row)
    result = ReportResult("employees", "Employee-wise report", describe_filters(f))
    assigned = len(tickets) - len(groups.get(None, []))
    result.summary = [("Employees with tickets", len(people), "int"), ("Assigned tickets", assigned, "int"),
                      ("Unassigned tickets", len(groups.get(None, [])), "int")]
    result.sections.append(Section("Assignees", cols, rows, note=_truncation_note(truncated), key="employees"))
    if people:
        top = people[:15]
        result.chart = {"type": "bar", "title": "Tickets per assignee", "labels": [ticket_services.assignee_label(u, with_username=False) for u in top],
                        "datasets": [{"label": "Resolved / closed", "data": [sum(1 for t in groups[u] if t.status in DONE) for u in top]},
                                     {"label": "Unresolved", "data": [sum(1 for t in groups[u] if t.status in UNRESOLVED) for u in top]}],
                        "stacked": True}
    return result


# ------------------------------------------------------------------ department-wise
def department_report(user, f: ReportFilters) -> ReportResult:
    tickets, truncated = _load(period_tickets(user, f))
    ids = [t.pk for t in tickets]
    show_sla = can_see_sla(user)
    sla = sla_map(ids) if show_sla else {}
    reopened = reopened_ids(ids)
    groups = defaultdict(list)
    for t in tickets:
        groups[t.requester.department].append(t)
    cols = [Column("Department"), Column("Tickets", "int"), Column("Unresolved", "int"), Column("Resolved / closed", "int"),
            Column("Critical / high", "int"), Column("Avg. resolution", "hours"), Column("Reopened", "int")]
    if show_sla:
        cols.append(Column("SLA breaches", "int"))
    depts = sorted((d for d in groups if d is not None), key=lambda d: (-len(groups[d]), d.name.lower()))
    rows = []
    for d in depts + ([None] if None in groups else []):
        g = _group_stats(groups[d], sla, reopened, show_sla)
        row = [d.full_path if d else "(no department)", g["total"], g["unresolved"], g["resolved"], g["high"], g["avg"], g["reopened"]]
        if show_sla:
            row.append(g["breaches"])
        rows.append(row)
    total = _group_stats(tickets, sla, reopened, show_sla)
    totals = ["All departments", total["total"], total["unresolved"], total["resolved"], total["high"], total["avg"], total["reopened"]]
    if show_sla:
        totals.append(total["breaches"])
    result = ReportResult("departments", "Department-wise report", describe_filters(f))
    result.summary = [("Departments", len(depts), "int"), ("Tickets", total["total"], "int"),
                      ("Unresolved", total["unresolved"], "int"), ("Avg. resolution time", total["avg"], "hours")]
    result.sections.append(Section("Departments (by requester)", cols, rows, totals=totals if rows else None,
                                   note=_truncation_note(truncated), key="departments"))
    if depts:
        top = depts[:15]
        result.chart = {"type": "bar", "title": "Tickets per department", "labels": [d.name for d in top],
                        "datasets": [{"label": "Tickets", "data": [len(groups[d]) for d in top]}]}
    return result


# ------------------------------------------------------------------ monthly / yearly
def _bucket(dt, mode):
    local = timezone.localtime(dt)
    return (local.year, local.month) if mode == "monthly" else local.year


class _Buckets:
    """`_bucket` for many timestamps: the start of each local month/year is worked out once, then each timestamp is
    placed by comparison (bisect) instead of a time-zone conversion per value (audit LT-07, Dec 2026: 135,810
    conversions for one monthly report at 100,000 tickets). Same result as `_bucket` inside [start, end)."""

    def __init__(self, keys, mode):
        self.keys = keys
        self.starts = [_start(date(k[0], k[1], 1) if mode == "monthly" else date(k, 1, 1)) for k in keys]

    def __call__(self, dt):
        return self.keys[bisect_right(self.starts, dt) - 1]


def period_report(user, f: ReportFilters) -> ReportResult:
    today = timezone.localdate()
    mode = f.mode if f.mode in ("monthly", "yearly") else "monthly"
    base = base_tickets(user, f)
    if mode == "monthly":
        year = f.year or today.year
        start, end = _start(date(year, 1, 1)), _start(date(year + 1, 1, 1))
        keys = [(year, m) for m in range(1, 13)]
        labels = [date(year, m, 1).strftime("%b %Y") for m in range(1, 13)]
        title, period_line = "Monthly report", f"Year {year}"
    else:
        first = base.order_by("created_at").values_list("created_at", flat=True).first()
        first_year = timezone.localtime(first).year if first else today.year
        first_year = max(first_year, today.year - YEARS_BACK + 1)
        start, end = _start(date(first_year, 1, 1)), _start(date(today.year + 1, 1, 1))
        keys = list(range(first_year, today.year + 1))
        labels = [str(y) for y in keys]
        title, period_line = "Yearly report", f"{first_year} - {today.year}"

    from django.db.models import Q
    window = Q(created_at__gte=start, created_at__lt=end) | Q(resolved_at__gte=start, resolved_at__lt=end) | \
        Q(closed_at__gte=start, closed_at__lt=end)
    # Only the three dates are read (audit QUERY-002, Dec 2026): loading whole tickets with their joined requester,
    # assignee and vendor rows took 0.9 s for 30,000 tickets. Months/years are still worked out in local time here.
    dates = base.filter(window).select_related(None).order_by().values_list("created_at", "resolved_at", "closed_at")
    show_sla = can_see_sla(user)
    bucket = _Buckets(keys, mode)
    created, resolved, closed, hours, breaches = Counter(), Counter(), Counter(), defaultdict(list), Counter()
    for created_at, resolved_at, closed_at in dates.iterator(chunk_size=2000):
        if start <= created_at < end:
            created[bucket(created_at)] += 1
        if resolved_at and start <= resolved_at < end:
            k = bucket(resolved_at)
            resolved[k] += 1
            hours[k].append((resolved_at - created_at).total_seconds() / 3600 if resolved_at >= created_at else None)
        if closed_at and start <= closed_at < end:
            closed[bucket(closed_at)] += 1
    if show_sla:
        breach_dates = TicketSLA.objects.filter(ticket__in=base.values("pk")).filter(
            Q(response_breached_at__gte=start, response_breached_at__lt=end) |
            Q(resolution_breached_at__gte=start, resolution_breached_at__lt=end)).order_by().values_list(
            "response_breached_at", "resolution_breached_at")
        for pair in breach_dates.iterator(chunk_size=2000):
            for when in pair:
                if when and start <= when < end:
                    breaches[bucket(when)] += 1

    cols = [Column("Month" if mode == "monthly" else "Year"), Column("Created", "int"), Column("Resolved", "int"),
            Column("Closed", "int"), Column("Avg. resolution", "hours")]
    if show_sla:
        cols.append(Column("SLA breaches", "int"))
    rows = []
    for k, label in zip(keys, labels):
        row = [label, created[k], resolved[k], closed[k], average(hours[k])]
        if show_sla:
            row.append(breaches[k])
        rows.append(row)
    all_hours = [h for k in keys for h in hours[k]]
    totals = ["Total", sum(created.values()), sum(resolved.values()), sum(closed.values()), average(all_hours)]
    if show_sla:
        totals.append(sum(breaches.values()))

    result = ReportResult(f"periods-{mode}", title, [period_line] + [x for x in describe_filters(f, dates=False)
                                                                    if x != ALL_TICKETS])
    result.summary = [("Created", totals[1], "int"), ("Resolved", totals[2], "int"), ("Closed", totals[3], "int"),
                      ("Avg. resolution time", totals[4], "hours")]
    if show_sla:
        result.summary.append(("SLA breaches", totals[5], "int"))
    result.sections.append(Section("Months" if mode == "monthly" else "Years", cols, rows, totals=totals, key="periods",
                                   note="Each ticket is counted in the period in which it was created, resolved or closed "
                                        "(resolution time = created to resolved)."))
    result.chart = {"type": "bar", "title": "Created and resolved", "labels": labels,
                    "datasets": [{"label": "Created", "data": [created[k] for k in keys]},
                                 {"label": "Resolved", "data": [resolved[k] for k in keys]}]}
    return result


# ------------------------------------------------------------------ registry
@dataclass(frozen=True)
class ReportDef:
    key: str
    title: str
    permission: str
    builder: object
    icon: str
    description: str
    filters: tuple


DIMENSIONS = ("department", "category", "priority", "vendor")
REPORTS = {
    "tickets": ReportDef("tickets", "Ticket report", "reports.view_ticket_reports", ticket_report, "icon-ticket",
                         "Tickets created in a period: totals, by status, priority and category, and the full list.",
                         ("date_from", "date_to", "status", *DIMENSIONS)),
    "vendors": ReportDef("vendors", "Vendor performance", "reports.view_vendor_reports", vendor_report, "icon-building-2",
                         "Per vendor: tickets, resolution rate and time, reopened tickets, SLA results and incidents.",
                         ("date_from", "date_to", "category", "priority", "vendor")),
    "sla": ReportDef("sla", "SLA compliance", "reports.view_sla_reports", sla_report, "icon-gauge",
                     "Response and resolution targets kept, by priority and by vendor.",
                     ("date_from", "date_to", *DIMENSIONS)),
    "employees": ReportDef("employees", "Employee-wise", "reports.view_ticket_reports", employee_report, "icon-id-card",
                           "Per assignee: tickets assigned, resolved, unresolved, resolution time, SLA breaches.",
                           ("date_from", "date_to", *DIMENSIONS)),
    "departments": ReportDef("departments", "Department-wise", "reports.view_ticket_reports", department_report, "icon-network",
                             "Per requester department (with sub-departments): tickets, unresolved, resolution time.",
                             ("date_from", "date_to", "category", "priority", "vendor")),
    "periods": ReportDef("periods", "Monthly & yearly", "reports.view_ticket_reports", period_report, "icon-calendar",
                         "Created, resolved and closed tickets per month of a year, or per year.",
                         ("mode", "year", *DIMENSIONS)),
}


def can_use(user, report_def):
    """Reports are internal: vendor users never get them, whatever permissions they hold."""
    return not getattr(user, "vendor_id", None) and user.has_perm(report_def.permission)


def available_reports(user):
    return [r for r in REPORTS.values() if can_use(user, r)]
