from django import template
from django.utils import timezone

from apps.sla import services
from apps.sla.models import TicketSLA

register = template.Library()

KIND = {"running": "info", "at_risk": "warning", "breached": "danger", "paused": "inactive", "met": "done", "met_late": "danger"}


@register.filter
def sla_kind(state):
    return KIND.get(state, "inactive")


@register.filter
def sla_label(state):
    return services.STATE_LABELS.get(state, "")


@register.filter
def duration(minutes):
    return services.human_minutes(minutes)


@register.filter
def percent_cap(value):
    try:
        return max(0, min(100, int(value)))
    except (TypeError, ValueError):
        return 0


@register.simple_tag(takes_context=True)
def sla_status_map(context, tickets):
    """{ticket_id: state} for the tickets of a list page; empty if the user may not see SLA data."""
    user = context["request"].user
    if not user.has_perm("sla.view_ticketsla"):
        return {}
    return {ticket_id: state for ticket_id, (_, state) in services.list_states([t.pk for t in tickets]).items()}


@register.simple_tag(takes_context=True)
def sla_info_map(context, tickets, state=True):
    """{ticket_id: {"state", "due", "paused"}} for list pages, the state in working time (three queries for
    any number of rows; one with state=False, for a page that shows only the due date); empty without
    `sla.view_ticketsla`."""
    user = context["request"].user
    if not user.has_perm("sla.view_ticketsla"):
        return {}
    ids = [t.pk for t in tickets]
    rows = (services.list_states(ids).values() if state
            else [(sla, "") for sla in TicketSLA.objects.filter(ticket__in=ids)])
    out = {}
    for sla, sla_state in rows:
        due = sla.resolution_due_at
        if sla.responded_at is None and sla.response_due_at and (due is None or sla.response_due_at < due):
            due = sla.response_due_at
        out[sla.ticket_id] = {"state": sla_state, "due": None if sla.resolution_met_at else due,
                              "paused": sla.is_paused}
    return out


@register.filter
def lookup(mapping, key):
    return mapping.get(key) if mapping else None


@register.simple_tag
def sla_state_for(state_map, ticket_id):
    return state_map.get(ticket_id, "")


@register.inclusion_tag("sla/_ticket_panel.html", takes_context=True)
def ticket_sla_panel(context, ticket):
    user = context["request"].user
    if not user.has_perm("sla.view_ticketsla"):
        return {"allowed": False}
    sla = TicketSLA.objects.select_related("policy__calendar").prefetch_related("pauses").filter(ticket=ticket).first()
    if sla is None:
        return {"allowed": True, "sla": None, "ticket_status": ticket.status}
    status = services.evaluate(sla)
    breached = any(m.state in ("breached", "met_late") for m in status.metrics)
    return {"allowed": True, "sla": sla, "status": status, "calendar": sla.policy.calendar, "breached": breached}


@register.inclusion_tag("sla/_header_chip.html", takes_context=True)
def ticket_sla_chip(context, ticket):
    """The one SLA fact for the record header (UI/UX audit M4): the most urgent open target, or the final result.

    Same evaluation as the Service level panel, so header and panel always agree. Nothing without
    `sla.view_ticketsla` or without an SLA record.
    """
    if not context["request"].user.has_perm("sla.view_ticketsla"):
        return {}
    sla = TicketSLA.objects.select_related("policy__calendar").prefetch_related("pauses").filter(ticket=ticket).first()
    if sla is None:
        return {}
    status = services.evaluate(sla)
    open_metrics = [m for m in status.metrics if m.is_open]
    metric = min(open_metrics, key=lambda m: services.STATE_ORDER[m.state]) if open_metrics else None
    name = services.METRIC_LABELS[metric.kind] if metric else ""
    if status.is_paused and (metric is None or metric.state != "breached"):
        state, text = "paused", "SLA clock paused"
    elif metric is None:
        state = "met_late" if any(m.state == "met_late" for m in status.metrics) else "met"
        text = "SLA met late" if state == "met_late" else "SLA met"
    elif metric.state == "breached":
        state, text = "breached", f"{name} breached"
    else:
        state = metric.state
        left = int((metric.due_at - timezone.now()).total_seconds() // 60) if metric.due_at else None
        text = f"{name} due in {services.human_minutes(left)}" if left is not None and left < 24 * 60 else (
            f"{name} due {timezone.localtime(metric.due_at):%d %b, %H:%M}" if metric.due_at else f"{name} running")
    return {"chip": {"state": state, "text": text}}


@register.filter
def week_strip(calendar):
    """[(short name, full name, is working day)] in the calendar's display order, for the week strip."""
    from apps.sla.models import WEEKDAY_CHOICES

    working = set(calendar.weekdays)
    return [(str(name)[:3], name, number in working) for number, name in WEEKDAY_CHOICES]
