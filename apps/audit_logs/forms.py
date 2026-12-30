from django import forms
from django.contrib.contenttypes.models import ContentType
from django.db.models import OuterRef, Subquery

from apps.common.forms import BootstrapFormMixin

from .labels import record_type
from .models import AuditAction, AuditLog, LoginEvent

DATE = forms.DateInput(attrs={"type": "date"})


class AuditLogFilterForm(BootstrapFormMixin, forms.Form):
    q = forms.CharField(required=False, label="Search", widget=forms.TextInput(attrs={"placeholder": "Record name"}))
    actor = forms.CharField(required=False, label="Actor", widget=forms.TextInput(attrs={"placeholder": "Username"}))
    action = forms.ChoiceField(required=False, choices=[("", "All actions")] + list(AuditAction.choices))
    model = forms.ModelChoiceField(ContentType.objects.none(), required=False, empty_label="All record types")
    object_id = forms.CharField(required=False, label="Record ID")
    date_from = forms.DateField(required=False, label="From", widget=DATE)
    date_to = forms.DateField(required=False, label="To", widget=DATE)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # one index look-up per record type instead of joining the whole audit log (audit QUERY-009, Dec 2026:
        # 287-415 ms on PostgreSQL at 1,000,000 entries, growing with the log). Same types, same order.
        # "The first entry of this type" instead of EXISTS (audit of 25 Dec 2026): PostgreSQL answered EXISTS by reading
        # the whole content-type index (62-123 ms). The order is the one of `audit_target_idx`, so both databases take
        # one entry from that index per type.
        first_entry = AuditLog.objects.filter(content_type=OuterRef("pk")).order_by("object_id").values("pk")[:1]
        qs = ContentType.objects.annotate(first_entry=Subquery(first_entry)).filter(first_entry__isnull=False).order_by(
            "app_label", "model")
        self.fields["model"].queryset = qs
        self.fields["model"].label_from_instance = record_type


class LoginHistoryFilterForm(BootstrapFormMixin, forms.Form):
    q = forms.CharField(required=False, label="Username", widget=forms.TextInput(attrs={"placeholder": "Username"}))
    event = forms.ChoiceField(required=False, choices=[("", "All events")] + list(LoginEvent.choices))
    date_from = forms.DateField(required=False, label="From", widget=DATE)
    date_to = forms.DateField(required=False, label="To", widget=DATE)
