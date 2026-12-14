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
