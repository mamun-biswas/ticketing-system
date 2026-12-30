"""Shared parts of the reports (Phase 9): result objects, filters and helpers. Split out of services.py (technical
audit ARCH-004, Dec 2026); `reports.services` re-exports every name, so existing imports keep working.
Row limits (`MAX_ROWS`, `PDF_MAX_ROWS`), the report builders and the registry stay in services.py.
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from django.utils import timezone

from apps.accounts.models import Department
from apps.sla.models import TicketSLA
from apps.tickets import services as ticket_services
from apps.tickets.models import Ticket, TicketHistory

S = Ticket.Status
P = Ticket.Priority
UNRESOLVED = (S.NEW, S.OPEN, S.IN_PROGRESS, S.PENDING, S.REOPENED)
DONE = (S.RESOLVED, S.CLOSED)
PRIORITY_ORDER = (P.CRITICAL, P.HIGH, P.MEDIUM, P.LOW)
STATUS_COLORS = {S.APPROVAL: "#a855f7", S.NEW: "#6366f1", S.OPEN: "#0ea5e9", S.IN_PROGRESS: "#14b8a6",
                 S.PENDING: "#f59e0b", S.RESOLVED: "#10b981", S.CLOSED: "#64748b", S.REOPENED: "#ef4444",
                 S.REJECTED: "#94a3b8"}
MAX_RANGE_DAYS = 366 * 5   # longest allowed date range
# Status filter of the ticket report (Dec 2026): the statuses themselves plus the same "active" group as the ticket list.
STATUS_ACTIVE = "active"
STATUS_FILTER_CHOICES = [(STATUS_ACTIVE, "Not resolved/closed"), *S.choices]
ALL_TICKETS = "All tickets you may see"


# ------------------------------------------------------------------ result objects
@dataclass
class Column:
    label: str
    kind: str = "text"  # text | int | hours | pct | datetime | link


@dataclass
class Section:
    title: str
    columns: list
    rows: list
    totals: list | None = None
    note: str = ""
    key: str = ""
    paginate: bool = False


@dataclass
class ReportResult:
    key: str
    title: str
    filters: list = field(default_factory=list)     # human-readable filter lines
    summary: list = field(default_factory=list)     # (label, value, kind)
    sections: list = field(default_factory=list)
    chart: dict | None = None
    generated_at: datetime = field(default_factory=timezone.now)
    generated_by: str = ""                          # name printed on the exports (set by the view)


@dataclass
class ReportFilters:
    date_from: date | None = None
    date_to: date | None = None
    department: Department | None = None
    category: object = None
    subcategory: object = None
    priority: str = ""
    status: str = ""
    vendor: object = None
    year: int | None = None
    mode: str = "monthly"

    @classmethod
    def from_cleaned(cls, data):
        return cls(**{k: data.get(k) for k in ("date_from", "date_to", "department", "category", "subcategory", "vendor",
                                               "year")},
                   priority=data.get("priority") or "", status=data.get("status") or "", mode=data.get("mode") or "monthly")


def default_range(today=None):
    """Default period: the last 30 days including today."""
    today = today or timezone.localdate()
    return today - timedelta(days=29), today


# ------------------------------------------------------------------ helpers
def _start(d):
    return timezone.make_aware(datetime.combine(d, time.min))


def _end(d):  # exclusive
    return _start(d + timedelta(days=1))


def department_ids(department):
    """The department and all of its sub-departments."""
    children = defaultdict(list)
    for pk, parent_id in Department.objects.values_list("pk", "parent_id"):
        children[parent_id].append(pk)
    out, todo = set(), [department.pk]
    while todo:
        pk = todo.pop()
        if pk not in out:
            out.add(pk)
            todo.extend(children.get(pk, []))
    return out


def status_values(status):
    """The ticket statuses a status filter value stands for (empty filter = every status)."""
    if not status:
        return tuple(S.values)
    return UNRESOLVED if status == STATUS_ACTIVE else (status,)


def base_tickets(user, f: ReportFilters):
    """Visible tickets narrowed by the dimension filters (not by date)."""
    qs = ticket_services.visible_tickets(user).select_related("requester__department", "assignee__department", "assignee__vendor")
    if f.department:
        qs = qs.filter(requester__department_id__in=department_ids(f.department))
    if f.category:
        qs = qs.filter(category=f.category)
    if f.subcategory:
        qs = qs.filter(subcategory=f.subcategory)
    if f.priority:
        qs = qs.filter(priority=f.priority)
    if f.status:
        qs = qs.filter(status__in=status_values(f.status))
    if f.vendor:
        qs = qs.filter(vendor=f.vendor)
    return qs


def period_tickets(user, f: ReportFilters):
    """Tickets created inside the selected date range."""
    qs = base_tickets(user, f)
    if f.date_from:
        qs = qs.filter(created_at__gte=_start(f.date_from))
    if f.date_to:
        qs = qs.filter(created_at__lt=_end(f.date_to))
    return qs


def resolution_hours(ticket):
    if ticket.resolved_at and ticket.resolved_at >= ticket.created_at:
        return (ticket.resolved_at - ticket.created_at).total_seconds() / 3600
    return None


def average(values):
    values = [v for v in values if v is not None]
    return round(sum(values) / len(values), 1) if values else None


def percent(part, whole):
    return round(part * 100 / whole) if whole else None


def reopened_ids(ticket_ids):
    return set(TicketHistory.objects.filter(ticket_id__in=ticket_ids, field="status", new_value=S.REOPENED.label)
               .values_list("ticket_id", flat=True))


SLA_REPORT_FIELDS = ("ticket", "response_breached", "resolution_breached", "resolution_met_at")


def sla_map(ticket_ids):
    """{ticket id: its SLA record} with only the fields the reports read (`sla_breached`, met/breached counts; audit
    LT-07, Dec 2026)."""
    return {s.ticket_id: s for s in TicketSLA.objects.filter(ticket_id__in=ticket_ids).only(*SLA_REPORT_FIELDS)}


def sla_breached(sla):
    return bool(sla and (sla.response_breached or sla.resolution_breached))


def can_see_sla(user):
    return user.has_perm("sla.view_ticketsla")


def describe_filters(f: ReportFilters, *, dates=True):
    lines = []
    if dates and (f.date_from or f.date_to):
        lines.append(f"Created: {f.date_from:%d %b %Y} - {f.date_to:%d %b %Y}" if f.date_from and f.date_to
                     else f"Created from {f.date_from:%d %b %Y}" if f.date_from else f"Created until {f.date_to:%d %b %Y}")
    if f.status:
        lines.append(f"Status: {dict(STATUS_FILTER_CHOICES)[f.status]}")
    if f.department:
        lines.append(f"Requester department: {f.department.name} (incl. sub-departments)")
    if f.category:
        lines.append(f"Category: {f.category.name}")
    if f.subcategory:
        lines.append(f"Subcategory: {f.subcategory}")
    if f.priority:
        lines.append(f"Priority: {P(f.priority).label}")
    if f.vendor:
        lines.append(f"Vendor: {f.vendor.name}")
    return lines or [ALL_TICKETS]


def _group_stats(tickets, sla, reopened, show_sla):
    """Shared figures for a group of tickets."""
    done = [t for t in tickets if t.status in DONE]
    row = {
        "total": len(tickets),
        "unresolved": sum(1 for t in tickets if t.status in UNRESOLVED),
        "resolved": len(done),
        "avg": average(resolution_hours(t) for t in done),
        "reopened": sum(1 for t in tickets if t.pk in reopened),
        "high": sum(1 for t in tickets if t.priority in (P.CRITICAL, P.HIGH)),
    }
    if show_sla:
        row["breaches"] = sum(1 for t in tickets if sla_breached(sla.get(t.pk)))
        evaluated = [s for s in (sla.get(t.pk) for t in tickets) if s and (s.resolution_met_at or s.resolution_breached)]
        row["sla_pct"] = percent(sum(1 for s in evaluated if not s.resolution_breached), len(evaluated))
    return row
