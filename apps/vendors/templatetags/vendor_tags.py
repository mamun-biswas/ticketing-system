"""Display helpers for vendor and contract pages (no data changes)."""
from django import template
from django.utils import timezone

from apps.audit_logs.templatetags import audit_tags

register = template.Library()

DOC_ICONS = {"contract": "icon-file-pen-line", "sla": "icon-gauge", "invoice": "icon-receipt", "certificate": "icon-award",
             "report": "icon-file-chart-column", "other": "icon-file"}


@register.filter
def contract_progress(contract):
    """Share of the contract period already passed, 0-100 (0 before the start, 100 after the end)."""
    total = (contract.end_date - contract.start_date).days
    if total <= 0:
        return 100
    passed = (timezone.localdate() - contract.start_date).days
    return max(0, min(100, round(passed * 100 / total)))


@register.filter
def doc_icon(doc_type):
    return DOC_ICONS.get(doc_type, "icon-file")


RECORD_NAMES = {"vendor": "vendor", "vendorcontact": "contact", "vendorservice": "service", "vendorcontract": "contract",
                "vendordocument": "document"}


register.filter("audit_icon", audit_tags.audit_icon)
register.filter("audit_tone", audit_tags.audit_tone)


@register.filter
def record_name(content_type):
    """Plain name of the record type an audit entry is about ('contract', 'document' ...)."""
    model = getattr(content_type, "model", "") or ""
    return RECORD_NAMES.get(model, model)
