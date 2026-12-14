from django import forms
from django.contrib.contenttypes.models import ContentType

from apps.common.forms import BootstrapFormMixin

from .models import AuditAction, LoginEvent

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
        qs = ContentType.objects.filter(audit_entries__isnull=False).distinct().order_by("app_label", "model")
        self.fields["model"].queryset = qs
        self.fields["model"].label_from_instance = lambda ct: f"{ct.app_label} · {ct.model}"


class LoginHistoryFilterForm(BootstrapFormMixin, forms.Form):
    q = forms.CharField(required=False, label="Username", widget=forms.TextInput(attrs={"placeholder": "Username"}))
    event = forms.ChoiceField(required=False, choices=[("", "All events")] + list(LoginEvent.choices))
    date_from = forms.DateField(required=False, label="From", widget=DATE)
    date_to = forms.DateField(required=False, label="To", widget=DATE)
