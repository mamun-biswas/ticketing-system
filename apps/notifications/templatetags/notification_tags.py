"""Display helpers for the notification list (icon, colour family, day heading)."""
from datetime import timedelta

from django import template
from django.utils import timezone

register = template.Library()

KINDS = {
    "ticket_created": ("icon-ticket", "primary"), "ticket_assigned": ("icon-user-check", "primary"),
    "ticket_unassigned": ("icon-user-minus", "neutral"), "ticket_status": ("icon-refresh-cw", "info"),
    "ticket_reopened": ("icon-rotate-ccw", "warning"), "ticket_comment": ("icon-message-square-text", "info"),
    "sla_warning": ("icon-hourglass", "warning"), "sla_breach": ("icon-alarm-clock-off", "danger"),
    "incident_declared": ("icon-siren", "danger"), "incident_assigned": ("icon-user-check", "danger"),
    "incident_status": ("icon-refresh-cw", "danger"), "incident_update": ("icon-megaphone", "danger"),
    "kb_review": ("icon-book-open-check", "success"), "kb_published": ("icon-book-check", "success"),
    "kb_returned": ("icon-book-x", "warning"),
}


@register.filter
def notif_icon(event_type):
    return KINDS.get(event_type, ("icon-bell", "neutral"))[0]


@register.filter
def notif_tone(event_type):
    return KINDS.get(event_type, ("icon-bell", "neutral"))[1]


@register.filter
def day_label(value):
    """'Today', 'Yesterday' or a date, in local time - used to group notifications by day."""
    day = timezone.localtime(value).date()
    today = timezone.localdate()
    if day == today:
        return "Today"
    if day == today - timedelta(days=1):
        return "Yesterday"
    return day.strftime("%d %b %Y")
