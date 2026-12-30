"""Live dashboard figures (Phase 9). Everything is scoped to what the user may see:
tickets via `visible_tickets`, SLA figures only with `sla.view_ticketsla`, vendor statistics only for
internal users with `vendors.view_vendor`, incidents only with `incidents.view_incident`."""
from collections import Counter
from datetime import timedelta

from django.db.models import Count, OuterRef, Q, Subquery
from django.db.models.functions import TruncDate
from django.utils import timezone

from apps.incidents import services as incident_services
from apps.incidents.models import Incident
from apps.sla import services as sla_services
from apps.tickets import services as ticket_services
from apps.tickets.models import Ticket, TicketComment, TicketHistory

S = Ticket.Status
ACTIVE = (S.NEW, S.OPEN, S.IN_PROGRESS, S.REOPENED)      # being worked on
UNRESOLVED = ACTIVE + (S.PENDING,)
DONE = (S.RESOLVED, S.CLOSED)
# Fixed colours so a status/priority always looks the same (green = done, red = trouble).
STATUS_COLORS = {S.APPROVAL: "#a855f7", S.NEW: "#6366f1", S.OPEN: "#0ea5e9", S.IN_PROGRESS: "#14b8a6",
                 S.PENDING: "#f59e0b", S.RESOLVED: "#10b981", S.CLOSED: "#64748b", S.REOPENED: "#ef4444",
                 S.REJECTED: "#94a3b8"}
PRIORITY_COLORS = {"critical": "#ef4444", "high": "#f59e0b", "medium": "#0ea5e9", "low": "#94a3b8"}
TREND_DAYS = 30
RECENT_LIMIT = 10


def ticket_counts(qs):
    by_status = dict(qs.order_by().values_list("status").annotate(n=Count("id")))
    return {
        "total": sum(by_status.values()),
        "open": sum(by_status.get(s, 0) for s in ACTIVE),
        "pending": by_status.get(S.PENDING, 0),
        "resolved": sum(by_status.get(s, 0) for s in DONE),
        "by_status": by_status,
    }


def per_local_day(qs, field, since):
    """{local date: number of tickets} for `field` >= since, counted in the database (audit LT-06, Dec 2026).

    Same days as `timezone.localtime(value).date()` in Python (the active time zone, Asia/Dhaka by default), but only
    one row per day comes back instead of every timestamp (support dashboard 318 -> about 80 ms at 100,000 tickets)."""
    rows = (qs.order_by().filter(**{f"{field}__gte": since})
            .annotate(day=TruncDate(field, tzinfo=timezone.get_current_timezone()))
            .values("day").annotate(n=Count("pk")).values_list("day", "n"))
    return Counter(dict(rows))


def trend(qs, now, days=TREND_DAYS):
    today = timezone.localtime(now).date()
    first = today - timedelta(days=days - 1)
    since = timezone.make_aware(timezone.datetime.combine(first, timezone.datetime.min.time()))
    created = per_local_day(qs, "created_at", since)
    resolved = per_local_day(qs, "resolved_at", since)
    dates = [first + timedelta(days=i) for i in range(days)]
    return {"type": "bar", "title": f"Last {days} days", "labels": [d.strftime("%d %b") for d in dates],
            "datasets": [{"label": "Created", "data": [created[d] for d in dates]},
                         {"label": "Resolved", "data": [resolved[d] for d in dates]}]}


def sla_figures(user, now, running=None):
    """Overdue and at risk exactly as on the SLA overview (`running` = `sla.services.running_figures`), and the compliance
    of the last 30 days."""
    counts = (running or sla_services.running_figures(user, now))["counts"]
    return {"overdue": counts.get("breached", 0), "at_risk": counts.get("at_risk", 0),
            **sla_services.cached_figures("dashboard", user, lambda: compliance_figures(user, now))}


def compliance_figures(user, now):
    rows = sla_services.compliance(user, days=30, now=now)
    done = sum(r["resolved"] for r in rows)
    ok = sum(r["resolution_ok"] for r in rows)
    responded = sum(r["responded"] for r in rows)
    response_ok = sum(r["response_ok"] for r in rows)
    return {"resolution_pct": round(ok * 100 / done) if done else None, "resolution_total": done,
            "response_pct": round(response_ok * 100 / responded) if responded else None, "response_total": responded,
            "by_priority": rows}


def vendor_figures(qs, limit=8):
    rows = (qs.filter(vendor__isnull=False).order_by().values("vendor_id", "vendor__name")
            .annotate(total=Count("id"), unresolved=Count("id", filter=Q(status__in=UNRESOLVED)),
                      done=Count("id", filter=Q(status__in=DONE)))
            .order_by("-unresolved", "-total", "vendor__name")[:limit])
    return [{"id": r["vendor_id"], "name": r["vendor__name"], "total": r["total"], "unresolved": r["unresolved"],
             "done": r["done"], "pct": round(r["done"] * 100 / r["total"]) if r["total"] else 0} for r in rows]


def recent_activity(user, qs, limit=RECENT_LIMIT):
    """Newest ticket changes the user may see; `qs` = `visible_tickets(user)` (its rule is applied through
    `visible_ticket_ids(user)`, the same rows).

    People who see every ticket read the newest rows straight from the `(created_at, id)` index; filtering by "all
    tickets" made the database sort the whole history first (audit QUERY-003, Dec 2026)."""
    hidden = [f for f, perm in ticket_services.GATED_HISTORY_FIELDS.items() if not user.has_perm(perm)]
    rows = TicketHistory.objects.select_related("ticket", "actor")
    if not ticket_services.sees_every_ticket(user):
        # the id sub-query of the same rule as `qs` (UNION form for own tickets: faster here on PostgreSQL, Phase 4)
        rows = rows.filter(ticket__in=ticket_services.visible_ticket_ids(user))
    if hidden:
        rows = rows.exclude(field__in=hidden)
    return list(rows.order_by("-created_at", "-id")[:limit])


STATUS_KIND = {S.APPROVAL: "approval", S.NEW: "new", S.OPEN: "open", S.IN_PROGRESS: "progress", S.PENDING: "pending",
               S.RESOLVED: "resolved", S.CLOSED: "closed", S.REOPENED: "reopened", S.REJECTED: "rejected"}
OPTIONAL_STATUSES = (S.APPROVAL, S.REJECTED)  # vendor-ticket approval: shown in the pipeline only when used
ATTENTION_LIMIT = 5


def greeting(user, now):
    hour = timezone.localtime(now).hour
    part = "morning" if hour < 12 else "afternoon" if hour < 17 else "evening"
    return f"Good {part}, {user.first_name or user.get_username()}"


def pipeline(counts):
    """Ticket pipeline: one segment per status in workflow order, with its share of all tickets."""
    total = counts["total"]
    return [{"value": v, "label": label, "kind": STATUS_KIND[v], "count": counts["by_status"].get(v, 0),
             "pct": round(counts["by_status"].get(v, 0) * 100 / total, 1) if total else 0}
            for v, label in S.choices if v not in OPTIONAL_STATUSES or counts["by_status"].get(v)]


def attention(user, qs, running=None):
    """What to look at first: breached/at-risk SLAs (staff with SLA access), otherwise your newest unresolved tickets."""
    if running:
        rows = running["attention"][:ATTENTION_LIMIT]
        if rows:
            return "sla", [{"ticket": sla.ticket, "state": state,
                            "due": next((m.due_at for m in status.metrics if m.is_open and m.due_at), None)} for sla, status, state in rows]
    tickets = qs.filter(status__in=UNRESOLVED).order_by("-updated_at")[:ATTENTION_LIMIT]
    return "open", [{"ticket": t, "state": "", "due": None} for t in tickets]


ACTION_LIMIT = 5
SLA_URGENCY = {"breached": 0, "at_risk": 1}


def _with_last_reply(qs):
    """Annotate each ticket with the newest comment the requester/vendor can see (internal notes excluded)."""
    public = TicketComment.objects.filter(ticket=OuterRef("pk"), is_internal=False).order_by("-created_at", "-pk")
    return qs.annotate(last_reply_author=Subquery(public.values("author_id")[:1]),
                       last_reply_vendor=Subquery(public.values("author__vendor_id")[:1]),
                       last_reply_at=Subquery(public.values("created_at")[:1]))


def _reply_rows(tickets):
    from apps.accounts.models import User

    authors = User.objects.in_bulk({t.last_reply_author for t in tickets})
    return [{"ticket": t, "state": "", "note": f"{authors[t.last_reply_author].display_name} replied", "when": t.last_reply_at}
            for t in tickets]


def action_items(user, qs, now):
    """"Needs your action" for requesters and vendor users (UI/UX audit M5). Real data only, nothing for staff.

    Requester: own unresolved tickets (new, open, in progress, pending, reopened) whose latest visible comment is
    someone else's - an agent, a manager or the assigned vendor ("waiting for your reply"), and own resolved tickets to
    close or reopen (only with those permissions). Until Dec 2026 only `pending` tickets counted, so a reply on a ticket
    that was being worked on (e.g. assigned to a vendor user) never showed up for the requester. Vendor user: the vendor's unresolved tickets whose
    latest visible comment came from outside the vendor, then the other unresolved ones - breached/at-risk SLA first,
    then the longest without an update - and how many of the vendor's tickets wait for approval.
    """
    vendor_id = getattr(user, "vendor_id", None)
    if not vendor_id and (user.has_perm("tickets.change_ticket") or not user.has_perm("tickets.add_ticket")):
        # staff who work tickets: queues, SLA figures and "Needs attention" cover it; read-only roles (Auditor,
        # Vendor Manager) raise no tickets. Decided by permission, so custom roles behave the same way.
        return None
    groups = []
    qs = _with_last_reply(qs)
    if vendor_id:
        unresolved = qs.filter(status__in=UNRESOLVED)
        # latest visible comment from outside the vendor (staff have no vendor: NULL must count, so no plain exclude())
        waiting = unresolved.filter(Q(last_reply_vendor__isnull=True) | ~Q(last_reply_vendor=vendor_id),
                                    last_reply_author__isnull=False)
        # sub-queries, not id lists: a list grows with the vendor's tickets and SQLite refuses more than 32,766
        # parameters per query (audit QUERY-007, Dec 2026, same limit as QUERY-005)
        groups.append({"key": "reply", "title": "Waiting for your reply", "total": waiting.count(),
                       "hint": f"{getattr(user.vendor, 'name', 'Your organisation')} was asked something.",
                       "rows": _reply_rows(list(waiting.order_by("last_reply_at")[:ACTION_LIMIT]))})
        others = unresolved.exclude(pk__in=waiting.values("pk"))
        rest = list(others.order_by("updated_at"))
        states = {}
        if user.has_perm("sla.view_ticketsla"):
            from apps.sla.models import TicketSLA

            # in working time, like the other SLA figures of the dashboard (owner decision, 26 Dec 2026)
            states = sla_services.exact_states(TicketSLA.objects.filter(ticket__in=others.order_by().values("pk")), now)
        rest.sort(key=lambda t: (SLA_URGENCY.get(states.get(t.pk), 2), t.updated_at))
        groups.append({"key": "open", "title": f"Open for {user.vendor.name}", "total": len(rest),
                       "hint": "Most urgent first: breached or at-risk service levels, then the longest without an update.",
                       "rows": [{"ticket": t, "state": states.get(t.pk, ""), "note": "Updated", "when": t.updated_at}
                                for t in rest[:ACTION_LIMIT]]})
        return {"groups": groups, "approval": qs.filter(status=S.APPROVAL).count(), "vendor": user.vendor.name}
    own = qs.filter(requester=user)
    # same rule as for vendor users: any unresolved ticket where someone else wrote the latest visible comment
    waiting = own.filter(status__in=UNRESOLVED, last_reply_author__isnull=False).exclude(last_reply_author=user.pk)
    groups.append({"key": "reply", "title": "Waiting for your reply", "total": waiting.count(),
                   "hint": "Someone replied on these tickets - read it and answer if needed.",
                   "rows": _reply_rows(list(waiting.order_by("last_reply_at")[:ACTION_LIMIT]))})
    if user.has_perm("tickets.close_ticket") or user.has_perm("tickets.reopen_ticket"):
        resolved = own.filter(status=S.RESOLVED)
        groups.append({"key": "resolved", "title": "Resolved - is it fixed?", "total": resolved.count(),
                       "hint": "Close the ticket if it is fixed, or reopen it if not.",
                       "rows": [{"ticket": t, "state": "", "note": "Resolved", "when": t.resolved_at or t.updated_at}
                                for t in resolved.order_by("-resolved_at")[:ACTION_LIMIT]]})
    return {"groups": groups, "approval": None, "vendor": None}


def dashboard(user, now=None):
    now = now or timezone.now()
    qs = ticket_services.visible_tickets(user)
    counts = ticket_counts(qs)
    data = {"counts": counts, "is_vendor_user": bool(getattr(user, "vendor_id", None))}
    data["status_chart"] = {"type": "doughnut", "title": "Tickets by status", "labels": [label for _, label in S.choices],
                            "datasets": [{"label": "Tickets", "data": [counts["by_status"].get(v, 0) for v, _ in S.choices],
                                          "colors": [STATUS_COLORS[v] for v, _ in S.choices]}]}
    prio = dict(qs.filter(status__in=UNRESOLVED).order_by().values_list("priority").annotate(n=Count("id")))
    order = (Ticket.Priority.CRITICAL, Ticket.Priority.HIGH, Ticket.Priority.MEDIUM, Ticket.Priority.LOW)
    data["priority_rows"] = [(p.value, p.label, prio.get(p, 0)) for p in order]
    data["priority_chart"] = {"type": "bar", "title": "Unresolved tickets by priority", "labels": [p.label for p in order],
                              "datasets": [{"label": "Unresolved", "data": [prio.get(p, 0) for p in order],
                                                "colors": [PRIORITY_COLORS[p] for p in order]}]}
    data["trend_chart"] = trend(qs, now)
    if user.has_perm("tickets.change_ticket") or data["is_vendor_user"]:
        data["my_open"] = qs.filter(assignee=user, status__in=UNRESOLVED).count()
    if ticket_services.can_approve(user):
        data["awaiting_approval"] = qs.filter(status=S.APPROVAL).count()
    if user.has_perm("tickets.assign_ticket") and not data["is_vendor_user"]:
        data["unassigned"] = qs.filter(assignee__isnull=True, status__in=UNRESOLVED).count()
    running = None
    if user.has_perm("sla.view_ticketsla"):
        running = sla_services.running_figures(user, now)
        data["sla"] = sla_figures(user, now, running)
    if user.has_perm("vendors.view_vendor") and not data["is_vendor_user"]:
        data["vendors"] = vendor_figures(qs)
    if user.has_perm("incidents.view_incident"):
        active = (incident_services.visible_incidents(user)
                  .exclude(status__in=(Incident.Status.RESOLVED, Incident.Status.CLOSED)))
        sev = dict(active.order_by().values_list("severity").annotate(n=Count("id")))
        data["incidents"] = {"total": sum(sev.values()),
                             "by_severity": [(v, label.split(" - ")[0], sev.get(v, 0)) for v, label in Incident.Severity.choices]}
    data["recent"] = recent_activity(user, qs)
    data["greeting"] = greeting(user, now)
    data["pipeline"] = pipeline(counts)
    data["attention_kind"], data["attention"] = attention(user, qs, running)
    data["actions"] = action_items(user, qs, now)
    return data
