"""SLA engine.

Concepts
* Every ticket gets an SLA when it is created, from the active policy of its priority (targets are copied).
* The clock starts at ticket creation and counts working time of the policy's calendar (or 24x7).
* Pauses: while the ticket is Pending (if the policy says so) and while it is Resolved/Closed. Pauses are stored as
  intervals, so due dates are recomputed exactly (priority changes, calendar changes, reopening).
* Response is met by the first public comment of someone other than the requester, or when staff move the ticket to
  In progress / Pending / Resolved / Closed; resolving/closing also counts as response.
* Resolution is met when the ticket is Resolved or Closed (reopening resumes the clock; breaches stay on record).
* Breach flags are sticky facts. Escalation rules fire once per ticket when a % of the target has been used; they
  are evaluated by `run_check` (management command `check_sla` or the "Run SLA check now" button).
"""
import logging
import threading
import time
from collections import Counter, defaultdict
from dataclasses import dataclass
from types import SimpleNamespace
from datetime import timedelta
from typing import Optional

from django.conf import settings
from django.db import IntegrityError, connection, transaction
from django.db.models import Count, Q
from django.contrib.auth import get_user_model
from django.urls import reverse
from django.utils import timezone

from apps.audit_logs.models import AuditAction
from apps.audit_logs.services import log_action
from apps.notifications.models import EventType
from apps.notifications.services import notify, users_with_permission
from apps.tickets import services as ticket_services
from apps.tickets.models import Ticket

from .clock import WorkClock, compute_due, effective_elapsed
from .models import EscalationEvent, SLAPolicy, TicketSLA, TicketSLAPause

logger = logging.getLogger(__name__)
User = get_user_model()
T = Ticket.Status
AT_RISK_PERCENT = getattr(settings, "SLA_AT_RISK_PERCENT", 75)
FINAL = (T.RESOLVED, T.CLOSED)
PROGRESS_STATUSES = (T.IN_PROGRESS, T.PENDING, T.RESOLVED, T.CLOSED)

STATE_LABELS = {"running": "On track", "at_risk": "At risk", "breached": "Breached", "paused": "Paused",
                "met": "Met", "met_late": "Met late"}
STATE_ORDER = {"breached": 0, "at_risk": 1, "paused": 2, "running": 3, "met_late": 4, "met": 5}
METRIC_LABELS = {"response": "First response", "resolution": "Resolution"}


@dataclass
class MetricStatus:
    kind: str
    state: str
    target_minutes: int
    elapsed_seconds: int
    percent: float
    due_at: Optional[object]
    completed_at: Optional[object]

    @property
    def label(self):
        return STATE_LABELS[self.state]

    @property
    def is_open(self):
        return self.completed_at is None


@dataclass
class SLAStatus:
    response: MetricStatus
    resolution: MetricStatus
    is_paused: bool = False
    pause_reason: str = ""

    @property
    def metrics(self):
        return (self.response, self.resolution)

    @property
    def worst_open_state(self):
        open_states = [m.state for m in self.metrics if m.is_open]
        return min(open_states, key=STATE_ORDER.get) if open_states else "met"


# ------------------------------------------------------------------ clocks and policies
def get_clock(calendar, cache=None):
    key = calendar.pk if calendar is not None else None
    if cache is not None and key in cache:
        return cache[key]
    try:
        clock = WorkClock.for_calendar(calendar)
    except ValueError:  # an invalid calendar must never stop SLA tracking: fall back to 24x7
        logger.error("SLA calendar %s is invalid; using 24x7", calendar)
        clock = WorkClock()
    if cache is not None:
        cache[key] = clock
    return clock


def policy_for_priority(priority):
    return SLAPolicy.objects.select_related("calendar").filter(priority=priority, is_active=True).first()


def human_minutes(minutes):
    hours, mins = divmod(int(minutes), 60)
    if hours and mins:
        return f"{hours} h {mins} min"
    return f"{hours} h" if hours else f"{mins} min"


# ------------------------------------------------------------------ start / events
def attach_sla(ticket, now=None, start=None):
    """Start the SLA of a ticket (no-op if it already has one or its priority has no active policy).

    Tickets awaiting approval or rejected have no SLA; an approved vendor ticket starts at its approval (`start`).
    """
    now = now or timezone.now()
    if ticket.status in ("approval", "rejected"):
        return None
    existing = TicketSLA.objects.filter(ticket=ticket).first()
    if existing:
        return existing
    policy = policy_for_priority(ticket.priority)
    if policy is None:
        return None
    sla = TicketSLA.objects.create(ticket=ticket, policy=policy, start_at=start or ticket.created_at,
                                   response_minutes=policy.response_minutes, resolution_minutes=policy.resolution_minutes)
    sync_state(sla, ticket, now)
    refresh(sla, now)
    return sla


def sync_state(sla, ticket, now):
    """Align pause intervals and completion with the ticket's current status (idempotent)."""
    final = ticket.status in FINAL
    changed = []
    if final:
        if sla.resolution_met_at is None:
            sla.resolution_met_at = now
            changed.append("resolution_met_at")
        if sla.responded_at is None:  # resolving answers the ticket
            sla.responded_at = now
            changed.append("responded_at")
    elif sla.resolution_met_at is not None:  # reopened
        sla.resolution_met_at = None
        changed.append("resolution_met_at")
    if final:
        wanted = TicketSLAPause.Reason.RESOLVED
    elif ticket.status == T.PENDING and sla.policy.pause_while_pending:
        wanted = TicketSLAPause.Reason.PENDING
    else:
        wanted = ""
    open_pause = sla.pauses.filter(ended_at__isnull=True).first()
    if open_pause and open_pause.reason != wanted:
        open_pause.ended_at = now
        open_pause.save(update_fields=["ended_at"])
        open_pause = None
    if wanted and open_pause is None:
        TicketSLAPause.objects.create(sla=sla, started_at=now, reason=wanted)
    if sla.is_paused != bool(wanted) or sla.pause_reason != wanted:
        sla.is_paused, sla.pause_reason = bool(wanted), wanted
        changed += ["is_paused", "pause_reason"]
    if changed:
        sla.save(update_fields=changed + ["updated_at"])
    sla._prefetched_objects_cache = {}  # pauses changed: drop any prefetched copy
    return sla


def mark_response(sla, when=None):
    if sla.responded_at is None:
        sla.responded_at = when or timezone.now()
        sla.save(update_fields=["responded_at", "updated_at"])
        refresh(sla, sla.responded_at)


def reprioritize(sla, ticket, now=None):
    """The ticket's priority changed: switch to that priority's policy (keeps time already used)."""
    policy = policy_for_priority(ticket.priority)
    if policy is not None and policy.pk != sla.policy_id:
        sla.policy = policy
        sla.response_minutes, sla.resolution_minutes = policy.response_minutes, policy.resolution_minutes
        sla.save(update_fields=["policy", "response_minutes", "resolution_minutes", "updated_at"])
        sync_state(sla, ticket, now or timezone.now())
        refresh(sla, now)


# ------------------------------------------------------------------ evaluation
def _pauses(sla):
    loaded = getattr(sla, "pause_list", None)  # plain list from overview() (PERF-004)
    if loaded is not None:
        return list(loaded)
    prefetched = getattr(sla, "_prefetched_objects_cache", {}).get("pauses")
    return list(prefetched) if prefetched is not None else list(sla.pauses.all())


def evaluate(sla, now=None, cache=None, with_due=True):
    """Exact state of both metrics. `with_due=False` skips the due dates (the costliest part of the clock work) and
    leaves `due_at` None; states, elapsed time and percentages are the same (used to rank many SLAs, audit D1)."""
    now = now or timezone.now()
    clock = get_clock(sla.policy.calendar, cache)
    pauses = _pauses(sla)
    metrics = []
    for kind in ("response", "resolution"):
        target = (sla.response_minutes if kind == "response" else sla.resolution_minutes) * 60
        completed = sla.responded_at if kind == "response" else sla.resolution_met_at
        flagged = sla.response_breached if kind == "response" else sla.resolution_breached
        elapsed = effective_elapsed(clock, sla.start_at, pauses, completed or now)
        percent = elapsed / target * 100 if target else 0
        due = compute_due(clock, sla.start_at, target, pauses) if with_due else None
        if completed is not None:
            state = "met_late" if (elapsed > target or flagged) else "met"
        elif percent >= 100 or flagged:
            state = "breached"
        elif sla.is_paused:
            state = "paused"
        elif percent >= AT_RISK_PERCENT:
            state = "at_risk"
        else:
            state = "running"
        metrics.append(MetricStatus(kind, state, target // 60, elapsed, percent, due, completed))
    return SLAStatus(metrics[0], metrics[1], sla.is_paused, sla.pause_reason)


def _note_commit(sla):
    """Set `sla.committed` once the current save is really committed (at once when no transaction is open); a rollback
    drops it. Call it first inside a transaction, so that nothing else that runs after the commit can prevent it.
    `run_check` needs this also when a later step of the same ticket fails (audit PERF-011)."""
    transaction.on_commit(lambda: setattr(sla, "committed", True))


def record_breach(sla, kind, when):
    ticket = sla.ticket
    label = METRIC_LABELS[kind]
    ticket_services.record_history(ticket, None, "sla", "", f"{label} SLA breached")
    log_action(actor=None, action=AuditAction.SLA_EVENT, obj=ticket, changes={"sla": [None, f"{label} breached"]})


def refresh(sla, now=None, cache=None):
    """Recompute due dates and set (sticky) breach flags. Returns (status, newly_breached_kinds)."""
    now = now or timezone.now()
    status = evaluate(sla, now, cache)
    update, newly = [], []
    for metric in status.metrics:
        due_attr, flag_attr, at_attr = f"{metric.kind}_due_at", f"{metric.kind}_breached", f"{metric.kind}_breached_at"
        if getattr(sla, due_attr) != metric.due_at:
            setattr(sla, due_attr, metric.due_at)
            update.append(due_attr)
        if metric.state in ("breached", "met_late") and not getattr(sla, flag_attr):
            setattr(sla, flag_attr, True)
            setattr(sla, at_attr, metric.due_at or now)
            update += [flag_attr, at_attr]
            newly.append(metric.kind)
    if newly:
        # Several SLA checks can run at the same moment (job runner and Task Scheduler, or one per server process): only
        # the one that switches the flag from False to True records the breach, so it is recorded once (Phase 4, Dec
        # 2026; before, both recorded it - a duplicate history line and audit entry).
        update = [f for f in update if not f.endswith(("_breached", "_breached_at"))]
        claimed = []
        for kind in newly:
            with transaction.atomic():
                won = TicketSLA.objects.filter(pk=sla.pk, **{f"{kind}_breached": False}).update(
                    **{f"{kind}_breached": True, f"{kind}_breached_at": getattr(sla, f"{kind}_breached_at"),
                       "updated_at": timezone.now()})
                if won:
                    _note_commit(sla)
                    record_breach(sla, kind, now)
                    claimed.append(kind)
        newly = claimed
    if update:
        sla.save(update_fields=update + ["updated_at"])
        _note_commit(sla)
    return status, newly


def quick_state(sla, now=None):
    """Cheap state from stored fields only, with a wall-clock approximation for 'at risk'. Pages use the exact state
    instead (`list_states`, `running_figures`); there it only tells "met" from "met late" for finished tickets.

    "breached" (shown as overdue on the dashboard) means the same as in `evaluate`/`overview`: a target that is still
    open has passed. A late first answer no longer counts once it was given, and a finished ticket is "met_late"
    (owner decision DATA-001, 26 Dec 2026). The breach flags themselves stay for reports and compliance figures."""
    now = now or timezone.now()
    if sla.resolution_met_at is not None:
        return "met_late" if sla.response_breached or sla.resolution_breached else "met"
    if sla.resolution_breached or (sla.response_breached and sla.responded_at is None):
        return "breached"
    if sla.is_paused:
        return "paused"
    dues = [d for d in (sla.response_due_at if sla.responded_at is None else None, sla.resolution_due_at) if d]
    if not dues:
        return "running"
    due = min(dues)
    if now >= due:
        return "breached"
    span, used = (due - sla.start_at).total_seconds(), (now - sla.start_at).total_seconds()
    return "at_risk" if span > 0 and used / span * 100 >= AT_RISK_PERCENT else "running"


# ------------------------------------------------------------------ reading many SLAs
def with_pauses(qs):
    """The rows of `qs` as a list, each with `pause_list` (its pauses in time order), in two queries in total.

    The pauses are selected with a sub-query on `qs` instead of `prefetch_related("pauses")`: a prefetch sends every
    id as one IN (...) list, and SQLite refuses more than 32,766 parameters - above about 32,700 running SLAs the
    dashboards and the SLA overview failed and `run_check` stopped (audit QUERY-005, Dec 2026). The number of queries
    and parameters stays the same whatever the number of rows."""
    rows = list(qs)
    grouped = defaultdict(list)
    pauses = TicketSLAPause.objects.filter(sla__in=qs.order_by().values("pk")).order_by("sla_id", "started_at", "id")
    for pause in pauses.iterator(chunk_size=2000):
        grouped[pause.sla_id].append(pause)
    for row in rows:
        row.pause_list = grouped.get(row.pk, [])
    return rows


# ------------------------------------------------------------------ escalation
def _recipients(rule, ticket, cache=None):
    """Users to tell about an escalation: those the rule names who can see the ticket.

    `cache` (a dict kept for one `run_check`) reuses the manager list, each vendor's users and every user object, so
    each person's permissions are read once per run instead of once per escalation (audit PERF-005, Dec 2026)."""
    cache = {} if cache is None else cache

    def same_user(user):  # one object per person per run: Django caches permissions on the object
        return cache.setdefault(("user", user.pk), user)

    def loaded(key, load):
        if key not in cache:
            cache[key] = [same_user(u) for u in load()]
        return cache[key]

    users = []
    if rule.notify_assignee and ticket.assignee_id:
        users.append(same_user(ticket.assignee))
    if rule.notify_managers:
        users.extend(loaded("managers", lambda: users_with_permission("tickets", "assign_ticket")))
    if rule.notify_vendor and ticket.vendor_id:
        users.extend(loaded(("vendor", ticket.vendor_id),
                            lambda: User.objects.filter(vendor_id=ticket.vendor_id, is_active=True)))
    if rule.notify_user_id:
        person = cache.get(("user", rule.notify_user_id)) or same_user(rule.notify_user)
        if person.is_active:
            users.append(person)
    return [u for u in users if ticket_services.can_see_ticket(u, ticket)]


def process_escalations(sla, status, now):
    """Fire every escalation rule whose threshold has been reached (once per ticket and rule).

    `run_check` sets `sla.fired_rule_ids` (rules already fired, read for a whole chunk in one query) and
    `sla.recipient_cache` (see `_recipients`); without them the function reads what it needs itself."""
    fired = getattr(sla, "fired_rule_ids", None)
    if fired is None:
        fired = set(sla.escalations.values_list("rule_id", flat=True))
    cache = getattr(sla, "recipient_cache", None)
    count = 0
    ticket = sla.ticket
    for metric in status.metrics:
        if not metric.is_open:
            continue
        for rule in sla.policy.rules.all():
            if (not rule.is_active or rule.metric != metric.kind or rule.pk in fired or metric.percent < rule.at_percent):
                continue
            breach = rule.at_percent >= 100
            label = METRIC_LABELS[metric.kind]
            # One transaction per escalation: when another SLA check fires the same rule for the same ticket at the same
            # moment, the unique (sla, rule) row refuses the second one and its notifications are rolled back with it
            # - people are told once (Phase 4, Dec 2026; before, both checks notified and one logged an error).
            try:
                with transaction.atomic():
                    _note_commit(sla)
                    created = notify(
                        recipients=_recipients(rule, ticket, cache),
                        event_type=EventType.SLA_BREACH if breach else EventType.SLA_WARNING,
                        title=f"{ticket.number}: {label.lower()} SLA {'breached' if breach else 'at risk'}",
                        message=(f"{label} SLA of “{ticket.title}” has used {int(metric.percent)}% of its "
                                 f"{human_minutes(metric.target_minutes)} target (escalation level {rule.level})."),
                        link=reverse("tickets:ticket_detail", args=[ticket.pk]), target=ticket)
                    EscalationEvent.objects.create(sla=sla, rule=rule, fired_at=now, percent_used=int(metric.percent),
                                                   notified=len(created))
                    ticket_services.record_history(ticket, None, "sla", "",
                                                   f"Escalation level {rule.level}: {label.lower()} at {int(metric.percent)}%")
                    log_action(actor=None, action=AuditAction.SLA_EVENT, obj=ticket,
                               changes={"escalation": [None, f"level {rule.level}, {label.lower()} at {int(metric.percent)}%"]})
            except IntegrityError:
                if not EscalationEvent.objects.filter(sla=sla, rule=rule).exists():
                    raise
                fired.add(rule.pk)  # fired by the other check
                continue
            fired.add(rule.pk)
            count += 1
    return count


# Unresolved SLAs read per step of `run_check` (by id range: a fixed number of query parameters, QUERY-005), so memory
# stays bounded whatever the number of open tickets (audit PERF-005, Dec 2026). Small, because a ticket solved after its
# block was read is still alerted: 2000 -> 200 keeps that time short (audit PERF-011, Dec 2026).
RUN_CHECK_CHUNK = 200
# SQLite lets one connection write at a time, and a waiting one only looks again every 1 to 100 ms. The check saves so
# often (30,000 short saves for 7,905 tickets to catch up) that other people hardly got a turn and waited up to 9 s;
# this pause after each ticket that saved something lets them in (audit PERF-011). PostgreSQL needs none.
SQLITE_GAP_SECONDS = 0.005


def _unresolved_in_chunks(qs, size=None):
    """Yield (rows, fired) per id range of `qs`: rows with `pause_list`, fired = {sla id: set of fired rule ids}."""
    size = size or RUN_CHECK_CHUNK
    last = 0
    while True:
        rest = qs.filter(pk__gt=last).order_by("pk")
        boundary = list(rest.values_list("pk", flat=True)[size - 1:size])
        upper = boundary[0] if boundary else None
        chunk = rest.filter(pk__lte=upper) if upper is not None else rest
        rows = with_pauses(chunk)
        if not rows:
            return
        fired = defaultdict(set)
        for sla_id, rule_id in EscalationEvent.objects.filter(sla__in=chunk.order_by().values("pk")).values_list(
                "sla_id", "rule_id"):
            fired[sla_id].add(rule_id)
        yield rows, fired
        if upper is None:
            return
        last = upper


def run_check(now=None):
    """Refresh every unresolved SLA, record breaches and fire escalations. Returns a summary dict."""
    now = now or timezone.now()
    clear_figures_cache()
    cache = {}
    recipient_cache = {}  # one per run: managers, vendor users, user objects with their permissions (PERF-005)
    summary = Counter(checked=0, new_breaches=0, escalations=0, errors=0)
    qs = (TicketSLA.objects.filter(resolution_met_at__isnull=True)
          .select_related("ticket__assignee__vendor", "ticket__vendor", "ticket__requester", "policy__calendar")
          .prefetch_related("policy__rules"))  # few policies; pauses via with_pauses (QUERY-005)
    gap = SQLITE_GAP_SECONDS if connection.vendor == "sqlite" and not connection.in_atomic_block else 0
    for rows, fired in _unresolved_in_chunks(qs):
        for sla in rows:
            sla.fired_rule_ids = fired[sla.pk]
            sla.recipient_cache = recipient_cache
            sla.committed = False  # see _note_commit
            try:
                status, newly = refresh(sla, now, cache)
                summary["new_breaches"] += len(newly)
                summary["escalations"] += process_escalations(sla, status, now)
                summary["checked"] += 1
            except Exception:  # noqa: BLE001 - one bad ticket must not stop the whole check
                logger.exception("SLA check failed for ticket SLA %s", sla.pk)
                summary["errors"] += 1
            if gap and sla.committed:  # also when a later step of this ticket failed
                time.sleep(gap)  # every transaction of this ticket has ended here, so nobody waits for the pause
    return dict(summary)


# ------------------------------------------------------------------ views support
def active_slas(user):
    visible = ticket_services.visible_tickets(user).values("pk")
    return (TicketSLA.objects.filter(resolution_met_at__isnull=True, ticket__in=visible)
            .select_related("ticket__requester", "ticket__assignee__vendor", "ticket__vendor", "policy__calendar")
            .prefetch_related("pauses"))


EVALUATE_FIELDS = ("id", "ticket", "policy", "start_at", "response_minutes", "resolution_minutes", "responded_at",
                   "resolution_met_at", "response_breached", "resolution_breached", "is_paused", "pause_reason")
QUICK_STATE_FIELDS = ("id", "ticket_id", "response_breached", "resolution_breached", "resolution_met_at", "is_paused",
                      "responded_at", "response_due_at", "resolution_due_at", "start_at")


def quick_state_counts(slas, now=None):
    """`quick_state` of every SLA in the queryset, counted - reading only the stored fields it uses (PERF-004)."""
    now = now or timezone.now()
    rows = slas.select_related(None).prefetch_related(None).order_by().values(*QUICK_STATE_FIELDS)
    return Counter(quick_state(SimpleNamespace(**row), now) for row in rows.iterator(chunk_size=2000))


def list_states(ticket_ids, now=None):
    """{ticket id: (SLA record, state)} for the tickets of one list page, in working time like the ticket page, the
    dashboard and the SLA overview (owner decision, 26 Dec 2026; before, "at risk" was a clock-time estimate and counted
    nights and weekends). Finished tickets need no clock: met or met late."""
    now, cache = now or timezone.now(), {}
    states = {}
    for sla in with_pauses(TicketSLA.objects.filter(ticket__in=ticket_ids).select_related("policy__calendar").order_by("pk")):
        states[sla.ticket_id] = (sla, quick_state(sla, now) if sla.resolution_met_at is not None
                                 else evaluate(sla, now, cache, with_due=False).worst_open_state)
    return states


def _evaluated(slas, now, cache):
    """Yield (sla, exact status without due dates) for every SLA of the queryset, in id order.

    Only the columns the clock needs, and the few policies (with their calendars) attached from one small query instead
    of joined into every row (audit D1, Dec 2026: 590 -> about 250 ms for 10,000 running SLAs)."""
    rows = with_pauses(slas.select_related(None).prefetch_related(None).order_by("pk").only(*EVALUATE_FIELDS))
    policies = SLAPolicy.objects.select_related("calendar").in_bulk({sla.policy_id for sla in rows})
    for sla in rows:
        sla.policy = policies[sla.policy_id]
        yield sla, evaluate(sla, now, cache, with_due=False)


def exact_states(slas, now=None):
    """{ticket id: state of its most urgent open target}, in working time as on the SLA overview."""
    return {sla.ticket_id: status.worst_open_state for sla, status in _evaluated(slas, now or timezone.now(), {})}


def running_figures(user, now=None):
    """The figures about running SLAs for the dashboard and the SLA overview: one calculation in working time and one
    cached copy, so "overdue" and "at risk" are the same on both pages (owner decisions DATA-001 and of 26 Dec 2026;
    before, the dashboard counted "at risk" in clock time)."""
    return cached_figures("overview", user, lambda: {**overview(user, now=now), "computed_at": now or timezone.now()})


def overview(user, now=None, limit=50):
    """Exact state of every running SLA: counts, and the breached / at-risk ones most urgent first (at most `limit`).

    Every SLA is evaluated with only what the clock needs (policy calendar, pauses); ticket, people and vendor are
    loaded just for the rows returned (PERF-004, Dec 2026: 5-8 s -> 0.6-0.8 s for 12,000 running SLAs).
    Rows are read in id order, so equally urgent rows keep a stable order."""
    now = now or timezone.now()
    cache, counts, attention = {}, Counter(), []
    for sla, status in _evaluated(active_slas(user), now, cache):  # due dates only for the rows shown (audit D1)
        state = status.worst_open_state
        counts[state] += 1
        if state in ("breached", "at_risk"):
            attention.append((sla, status, state))
    attention.sort(key=lambda row: (STATE_ORDER[row[2]], -max(m.percent for m in row[1].metrics if m.is_open)))
    shown = attention[:limit]
    if shown:
        full = (TicketSLA.objects.select_related("ticket__requester", "ticket__assignee__vendor", "ticket__vendor",
                                                 "policy__calendar").in_bulk([sla.pk for sla, _, _ in shown]))
        pause_lists = {sla.pk: sla.pause_list for sla, _, _ in shown}
        shown = [(full[sla.pk], None, state) if sla.pk in full else (sla, status, state) for sla, status, state in shown]
        for sla in (row[0] for row in shown):
            sla.pause_list = pause_lists[sla.pk]
        shown = [(sla, status or evaluate(sla, now, cache), state) for sla, status, state in shown]
    return {"counts": dict(counts), "total": sum(counts.values()), "attention": shown, "attention_total": len(attention)}


def compliance(user, days=30, now=None):
    """Per priority: how many SLAs completed in the period and how many of them kept their targets."""
    now = now or timezone.now()
    since = now - timedelta(days=days)
    slas = TicketSLA.objects.filter(ticket__in=ticket_services.visible_tickets(user).values("pk"))
    rows = {p: {"priority": p, "label": Ticket.Priority(p).label, "resolved": 0, "resolution_ok": 0, "responded": 0, "response_ok": 0}
            for p in Ticket.Priority.values}
    # Counted by the database (audit QUERY-001, Dec 2026): only SLAs completed in the period are read, grouped by priority,
    # instead of loading every SLA record with its ticket into Python (0.9 s for 30,000 records).
    for done_field, breached_field, total_key, ok_key in (("responded_at", "response_breached", "responded", "response_ok"),
                                                          ("resolution_met_at", "resolution_breached", "resolved", "resolution_ok")):
        counts = (slas.filter(**{f"{done_field}__gte": since}).order_by().values("ticket__priority")
                  .annotate(total=Count("pk"), ok=Count("pk", filter=Q(**{breached_field: False}))))
        for item in counts:
            row = rows.get(item["ticket__priority"])
            if row is not None:
                row[total_key], row[ok_key] = item["total"], item["ok"]
    out = []
    for p in (Ticket.Priority.CRITICAL, Ticket.Priority.HIGH, Ticket.Priority.MEDIUM, Ticket.Priority.LOW):
        row = rows[p]
        row["resolution_pct"] = round(row["resolution_ok"] * 100 / row["resolved"]) if row["resolved"] else None
        row["response_pct"] = round(row["response_ok"] * 100 / row["responded"]) if row["responded"] else None
        out.append(row)
    return out


# ------------------------------------------------------------------ short-lived cache for page figures (Phase 10)
# Evaluating every running SLA costs time in proportion to the number of open tickets (about 0.3 s for 3,000).
# Dashboard and SLA-overview figures are therefore cached for SLA_FIGURES_CACHE_SECONDS (default 60). People who see
# all tickets share one cached copy; everyone else gets their own. "Run SLA check now" and `check_sla` start fresh.
_CACHE_VERSION_KEY = "sla-figures-version"


def _figures_scope(user):
    if getattr(user, "vendor_id", None) or not user.has_perm("tickets.view_all_tickets"):
        return f"user-{user.pk}"
    return "all"


def _cache_version():
    from django.core.cache import cache

    return cache.get_or_set(_CACHE_VERSION_KEY, 1, None)


def clear_figures_cache():
    from django.core.cache import cache

    try:
        cache.incr(_CACHE_VERSION_KEY)
    except ValueError:
        cache.set(_CACHE_VERSION_KEY, 2, None)


# One computation at a time per figure (technical audit ARCH-001, Dec 2026). Since page views no longer queue for the
# database write lock, several of them can find an expired figure at the same moment; each used to recompute it
# (6 at once took up to 13 s at 30,000 tickets instead of 2-4 s). Now one request recomputes while the others are
# served the previous copy; only a missing figure (first use, or after "Run SLA check now") makes them wait for it.
# Locks are per process, like the default (local-memory) cache; a fixed set keeps memory bounded.
_FIGURE_LOCKS = tuple(threading.Lock() for _ in range(32))
STALE_COPY_FACTOR = 5  # a previous copy is kept for 5 x the cache time, but only served while a refresh is running


def cached_figures(kind, user, compute):
    """Return compute() from the cache when it is younger than SLA_FIGURES_CACHE_SECONDS (0 = no cache)."""
    from django.conf import settings
    from django.core.cache import cache

    ttl = getattr(settings, "SLA_FIGURES_CACHE_SECONDS", 0)
    if not ttl:
        return compute()
    key = f"sla-figures:{_cache_version()}:{kind}:{_figures_scope(user)}"
    entry = cache.get(key)  # (fresh_until, value)
    if entry is not None and entry[0] > time.time():
        return entry[1]
    lock = _FIGURE_LOCKS[hash(key) % len(_FIGURE_LOCKS)]
    if entry is not None and not lock.acquire(blocking=False):
        return entry[1]  # another request is refreshing it right now
    if entry is None:
        lock.acquire()
    try:
        entry = cache.get(key)
        if entry is not None and entry[0] > time.time():
            return entry[1]  # refreshed while this request waited
        value = compute()
        cache.set(key, (time.time() + ttl, value), ttl * STALE_COPY_FACTOR)
        return value
    finally:
        lock.release()
