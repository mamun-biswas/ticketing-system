from datetime import timedelta

from django import template
from django.utils.html import format_html

from apps.incidents import services
from apps.incidents.models import Incident

register = template.Library()

SEVERITY_KIND = {"sev1": "danger", "sev2": "warning", "sev3": "info", "sev4": "inactive"}
STATUS_KIND = {"new": "planned", "investigating": "warning", "identified": "info", "monitoring": "info",
               "resolved": "done", "closed": "inactive"}


@register.filter
def severity_kind(value):
    return SEVERITY_KIND.get(value, "inactive")


@register.filter
def incident_status_kind(value):
    return STATUS_KIND.get(value, "inactive")


@register.filter
def human_duration(value):
    """timedelta -> '2 d 3 h', '4 h 15 min', '12 min'."""
    if not isinstance(value, timedelta):
        return ""
    minutes = int(value.total_seconds() // 60)
    days, rest = divmod(minutes, 1440)
    hours, mins = divmod(rest, 60)
    if days:
        return f"{days} d {hours} h" if hours else f"{days} d"
    if hours:
        return f"{hours} h {mins} min" if mins else f"{hours} h"
    return f"{mins} min"


@register.inclusion_tag("incidents/_ticket_panel.html", takes_context=True)
def ticket_incident_panel(context, ticket):
    """'Linked incidents' box on the ticket page (only for users who may view incidents)."""
    user = context["request"].user
    if not user.has_perm("incidents.view_incident"):
        return {"allowed": False}
    visible = services.visible_incidents(user)
    linked = list(visible.filter(ticket_links__ticket=ticket).distinct())
    choices = []
    can_link = user.has_perm("incidents.link_ticket")
    if can_link:
        choices = list(visible.exclude(pk__in=[i.pk for i in linked]).exclude(status=Incident.Status.CLOSED).order_by("-created_at")[:50])
    return {"allowed": True, "ticket": ticket, "linked": linked, "choices": choices, "can_link": can_link and bool(choices),
            "can_declare": user.has_perm("incidents.add_incident")}


SEVERITY_ICON = {"sev1": "icon-octagon-alert", "sev2": "icon-triangle-alert", "sev3": "icon-circle-alert", "sev4": "icon-info"}


@register.filter
def severity_icon(value):
    """Each severity has its own shape, so it is never told apart by colour alone."""
    return SEVERITY_ICON.get(value, "icon-info")


@register.filter
def sev_code(label):
    """'SEV1 - Critical' -> 'SEV1'."""
    return str(label).split(" - ")[0]


@register.filter
def sev_name(label):
    """'SEV1 - Critical' -> 'Critical'."""
    parts = str(label).split(" - ", 1)
    return parts[1] if len(parts) > 1 else parts[0]


@register.filter
def incident_event(u):
    """Icon, tone and an escaped sentence for one recorded change on the incident timeline."""
    field, old, new = u.field, u.old_value, u.new_value
    if field == "status" and not old:
        return {"icon": "icon-octagon-alert", "tone": "danger", "text": format_html("declared the incident")}
    if field == "status":
        tone = "ok" if new in ("Resolved", "Closed") else ""
        return {"icon": "icon-refresh-cw", "tone": tone, "text": format_html("changed the status from <b>{}</b> to <b>{}</b>", old, new)}
    if field == "severity":
        return {"icon": "icon-triangle-alert", "tone": "danger", "text": format_html("changed the severity from <b>{}</b> to <b>{}</b>", old, new)}
    if field == "owner":
        gone = not new or new == "Unassigned"
        return {"icon": "icon-user-check", "tone": "", "text": format_html("removed the owner <b>{}</b>", old)
                if gone else format_html("made <b>{}</b> the owner", new)}
    if field == "vendor":
        gone = not new or new == "None"
        return {"icon": "icon-building-2", "tone": "", "text": format_html("removed the vendor <b>{}</b>", old)
                if gone else format_html("set the vendor to <b>{}</b>", new)}
    if field == "linked ticket":
        if new == "unlinked":
            return {"icon": "icon-link", "tone": "", "text": format_html("unlinked ticket <b>{}</b>", old)}
        return {"icon": "icon-link", "tone": "", "text": format_html("linked ticket <b>{}</b>", new)}
    if field in ("resolution notes", "root cause", "preventive actions"):
        verb = "cleared" if new == "cleared" else "updated"
        return {"icon": "icon-book-check", "tone": "ok", "text": format_html("{} the {}", verb, field)}
    if field == "description" or field == "impact":
        return {"icon": "icon-pencil", "tone": "", "text": format_html("edited the {}", field)}
    label = field.replace("_", " ")
    if new and old:
        return {"icon": "icon-pencil", "tone": "", "text": format_html("changed the {} from <b>{}</b> to <b>{}</b>", label, old, new)}
    return {"icon": "icon-pencil", "tone": "", "text": format_html("changed the {}", label) if not new else format_html("set the {} to <b>{}</b>", label, new)}
