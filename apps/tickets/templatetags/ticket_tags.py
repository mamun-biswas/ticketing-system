from django import template
from django.utils.html import format_html

from apps.tickets import services

register = template.Library()


@register.inclusion_tag("tickets/_vendor_ticket_card.html", takes_context=True)
def vendor_ticket_card(context, vendor):
    """Ticket statistics for a vendor (only for users who can see all tickets)."""
    user = context["request"].user
    allowed = user.has_perm("tickets.view_ticket") and user.has_perm("tickets.view_all_tickets")
    return {"allowed": allowed, "vendor": vendor, "stats": services.vendor_ticket_stats(vendor, user) if allowed else None}


@register.filter
def status_kind(status):
    return {"approval": "warning", "new": "planned", "open": "info", "in_progress": "info", "pending": "warning",
            "resolved": "done", "closed": "inactive", "reopened": "danger", "rejected": "inactive"}.get(status, "inactive")


@register.filter
def status_dot(status):
    """Pipeline colour class for a status dot on a ticket status badge (.tv-st-*, visual refinement phase 1)."""
    return {"in_progress": "progress"}.get(status, status or "closed")


@register.filter
def priority_kind(priority):
    return {"low": "inactive", "medium": "planned", "high": "warning", "critical": "danger"}.get(priority, "inactive")


EDIT_FIELDS = {"title", "description", "category", "subcategory", "priority"}


@register.filter
def history_event(h):
    """Icon, tone and a plain-language sentence (HTML-escaped) for one ticket-history row."""
    field, old, new = h.field, h.old_value, h.new_value
    if field == "status" and not old and new == "New":
        return {"icon": "icon-circle-plus", "tone": "", "text": format_html("created the ticket")}
    if field == "status":
        return {"icon": "icon-refresh-cw", "tone": "", "text": format_html("changed the status from <b>{}</b> to <b>{}</b>", old, new)
                if old else format_html("set the status to <b>{}</b>", new)}
    if field == "assignee":
        return {"icon": "icon-user-check", "tone": "", "text": format_html("assigned the ticket to <b>{}</b>", new)
                if new else format_html("removed the assignee <b>{}</b>", old)}
    if field == "vendor":
        gone = not new or new == "None"
        return {"icon": "icon-building-2", "tone": "", "text": format_html("removed the vendor <b>{}</b>", old)
                if gone else format_html("set the vendor to <b>{}</b>", new)}
    if field == "resolution":
        return {"icon": "icon-circle-check-big", "tone": "ok", "text": format_html("recorded the resolution")}
    if field == "description":
        return {"icon": "icon-pencil", "tone": "", "text": format_html("edited the description")}
    if field in EDIT_FIELDS:
        return {"icon": "icon-pencil", "tone": "", "text": format_html("changed the {} from <b>{}</b> to <b>{}</b>", field, old or "none", new or "none")}
    if field == "sla":
        return {"icon": "icon-alarm-clock", "tone": "danger", "text": format_html("{}", new)}
    if field == "incident":
        return {"icon": "icon-octagon-alert", "tone": "danger" if "Linked" in new else "", "text": format_html("{}", new)}
    if field == "knowledge":
        return {"icon": "icon-book-open-text", "tone": "", "text": format_html("{}", new)}
    return {"icon": "icon-dot", "tone": "", "text": format_html("changed {} to <b>{}</b>", field, new)}


@register.filter
def preview_kind(attachment):
    """'image' / 'pdf' / 'text' / 'document' (server-converted Office or CSV) - '' only for unknown types."""
    from apps.common.uploads import preview_kind as kind

    return kind(getattr(attachment, "original_name", ""))


ICONS = {".png": "icon-image", ".jpg": "icon-image", ".jpeg": "icon-image", ".xlsx": "icon-file-spreadsheet",
         ".xls": "icon-file-spreadsheet", ".csv": "icon-file-spreadsheet", ".pptx": "icon-presentation",
         ".ppt": "icon-presentation"}


@register.filter
def attachment_icon(attachment):
    import os

    return ICONS.get(os.path.splitext(getattr(attachment, "original_name", ""))[1].lower(), "icon-file-text")
