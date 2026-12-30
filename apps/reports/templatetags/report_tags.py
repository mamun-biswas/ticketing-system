from django import template
from django.urls import reverse
from django.utils.html import format_html

from apps.reports.exporters import display

register = template.Library()


@register.filter
def report_cell(value, kind):
    """Render one report cell (auto-escaped; ticket links point to the permission-checked ticket page)."""
    if kind == "link" and value:
        number, pk = value
        return format_html('<a class="fw-semibold text-decoration-none" href="{}">{}</a>',
                           reverse("tickets:ticket_detail", args=[pk]), number)
    return display(value, kind)


@register.filter
def is_numeric_kind(kind):
    return kind in ("int", "hours", "pct")


@register.filter
def zip_columns(row, columns):
    return list(zip(row, columns))


@register.filter
def by_label(row, columns):
    """The row as {column label: value} for a hand-made layout: "Resolution time" -> `resolution_time`."""
    return {c.label.lower().replace(" ", "_"): value for value, c in zip(row, columns)}


@register.filter
def has_column(columns, label):
    return any(c.label == label for c in columns)


@register.filter
def status_value(label):
    """Ticket status value for its label ("In progress" -> "in_progress"), for the status badge."""
    from apps.tickets.models import Ticket

    return next((s.value for s in Ticket.Status if s.label == label), "")
