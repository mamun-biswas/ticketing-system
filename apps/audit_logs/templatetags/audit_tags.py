"""Display helpers for audit entries (icon, tone, badge kind). Read-only; no queries."""
from django import template

from apps.audit_logs.labels import record_type

register = template.Library()
register.filter("record_type", record_type)

# action -> (icon, stream tone, badge kind)
ACTIONS = {
    "create": ("icon-circle-plus", "ok", "done"),
    "update": ("icon-pencil", "", "planned"),
    "delete": ("icon-trash-2", "danger", "danger"),
    "activate": ("icon-circle-play", "ok", "done"),
    "deactivate": ("icon-archive", "", "inactive"),
    "password_reset": ("icon-key-round", "danger", "warning"),
    "password_change": ("icon-key-round", "", "warning"),
    "role_change": ("icon-shield", "danger", "warning"),
    "permission_change": ("icon-shield-alert", "danger", "warning"),
    "download": ("icon-download", "", "info"),
    "assign": ("icon-user-check", "", "info"),
    "status_change": ("icon-refresh-cw", "", "info"),
    "reopen": ("icon-rotate-ccw", "", "warning"),
    "comment": ("icon-message-square-text", "", "planned"),
    "sla_event": ("icon-alarm-clock", "danger", "danger"),
    "export": ("icon-file-down", "", "info"),
}
LOGIN_EVENTS = {"login": ("icon-log-in", "done"), "logout": ("icon-log-out", "inactive"), "login_failed": ("icon-shield-x", "danger")}


@register.filter
def audit_icon(action):
    return ACTIONS.get(action, ("icon-dot", "", "planned"))[0]


@register.filter
def audit_tone(action):
    return ACTIONS.get(action, ("", "", ""))[1]


@register.filter
def audit_kind(action):
    return ACTIONS.get(action, ("", "", "planned"))[2]


@register.filter
def login_icon(event):
    return LOGIN_EVENTS.get(event, ("icon-dot", "inactive"))[0]


@register.filter
def login_kind(event):
    return LOGIN_EVENTS.get(event, ("icon-dot", "inactive"))[1]
