import re

from django import forms
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.utils import timezone

from apps.common.forms import BootstrapFormMixin
from apps.vendors.models import Vendor

from . import services
from .models import Incident

User = get_user_model()
DT_FORMAT = "%Y-%m-%dT%H:%M"


def user_label(user):
    return f"{user.display_name} ({user.username})"


def started_at_field():
    return forms.DateTimeField(
        label="Started at", input_formats=[DT_FORMAT, "%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"],
        widget=forms.DateTimeInput(format=DT_FORMAT, attrs={"type": "datetime-local"}),
        help_text="When the problem began (not when it was reported).")


class IncidentCreateForm(BootstrapFormMixin, forms.ModelForm):
    started_at = started_at_field()
    tickets_text = forms.CharField(required=False, label="Linked tickets",
                                   help_text="Ticket numbers separated by commas or spaces, e.g. TKT-2030-000012, TKT-2030-000015.")

    class Meta:
        model = Incident
        fields = ["title", "description", "severity", "affected_service", "impact", "started_at", "vendor", "owner"]
        widgets = {"description": forms.Textarea(attrs={"rows": 5}), "impact": forms.Textarea(attrs={"rows": 3})}

    field_order = ["title", "description", "severity", "affected_service", "impact", "started_at", "owner", "vendor", "tickets_text"]

    def __init__(self, *args, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        self.tickets = []
        self.fields["started_at"].initial = timezone.localtime().replace(second=0, microsecond=0)
        self.fields["vendor"].queryset = Vendor.objects.filter(status="active").order_by("name")
        self.fields["vendor"].empty_label = "— No vendor involved —"
        self.fields["vendor"].required = False
        if user.has_perm("incidents.assign_incident"):
            self.fields["owner"].queryset = services.assignable_owners(user)
            self.fields["owner"].label_from_instance = user_label
            self.fields["owner"].empty_label = "— Unassigned —"
            self.fields["owner"].required = False
        else:
            del self.fields["owner"]
        if not user.has_perm("incidents.link_ticket"):
            del self.fields["tickets_text"]
        self.order_fields(self.field_order)

    def clean_title(self):
        return self.cleaned_data["title"].strip()

    def clean_tickets_text(self):
        numbers = [n for n in re.split(r"[,\s;]+", (self.cleaned_data.get("tickets_text") or "").strip()) if n]
        errors, tickets = [], []
        for number in dict.fromkeys(numbers):
            try:
                tickets.append(services.find_ticket(self.user, number))
            except ValidationError as exc:
                errors.extend(exc.messages)
        if errors:
            raise forms.ValidationError(errors)
        self.tickets = tickets
        return self.cleaned_data.get("tickets_text", "")


class IncidentEditForm(BootstrapFormMixin, forms.ModelForm):
    started_at = started_at_field()

    class Meta:
        model = Incident
        fields = ["title", "description", "severity", "affected_service", "impact", "started_at"]
        widgets = {"description": forms.Textarea(attrs={"rows": 5}), "impact": forms.Textarea(attrs={"rows": 3})}


class DocumentationForm(BootstrapFormMixin, forms.Form):
    resolution_notes = forms.CharField(required=False, label="What was done to resolve it", widget=forms.Textarea(attrs={"rows": 5}))
    root_cause = forms.CharField(required=False, label="Root cause", widget=forms.Textarea(attrs={"rows": 4}),
                                 help_text="Required to close SEV1 and SEV2 incidents.")
    preventive_actions = forms.CharField(required=False, label="Preventive / follow-up actions", widget=forms.Textarea(attrs={"rows": 4}))

    def __init__(self, *args, incident, **kwargs):
        kwargs.setdefault("initial", {f: getattr(incident, f) for f in ("resolution_notes", "root_cause", "preventive_actions")})
        super().__init__(*args, **kwargs)


class AssignForm(BootstrapFormMixin, forms.Form):
    owner = forms.ModelChoiceField(User.objects.none(), required=False, empty_label="— Unassigned —")
    vendor = forms.ModelChoiceField(Vendor.objects.none(), required=False, empty_label="— No vendor —")

    def __init__(self, *args, actor, incident, **kwargs):
        kwargs.setdefault("initial", {"owner": incident.owner_id, "vendor": incident.vendor_id})
        super().__init__(*args, **kwargs)
        owners = User.objects.filter(Q(pk__in=services.assignable_owners(actor).values("pk")) | Q(pk=incident.owner_id))
        self.fields["owner"].queryset = owners.order_by("username")
        self.fields["owner"].label_from_instance = user_label
        self.fields["vendor"].queryset = Vendor.objects.filter(Q(status="active") | Q(pk=incident.vendor_id)).order_by("name")


class StatusForm(BootstrapFormMixin, forms.Form):
    status = forms.ChoiceField(choices=())
    resolution_notes = forms.CharField(required=False, label="How it was resolved", widget=forms.Textarea(attrs={"rows": 3}),
                                       help_text="Required when resolving (unless already documented).")
    root_cause = forms.CharField(required=False, label="Root cause", widget=forms.Textarea(attrs={"rows": 2}),
                                 help_text="Required to close SEV1/SEV2 incidents.")
    preventive_actions = forms.CharField(required=False, label="Preventive actions", widget=forms.Textarea(attrs={"rows": 2}))
    reason = forms.CharField(required=False, label="Reason for reopening", widget=forms.Textarea(attrs={"rows": 2}))

    def __init__(self, *args, user, incident, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["status"].choices = services.allowed_status_choices(user, incident)


class UpdateForm(BootstrapFormMixin, forms.Form):
    message = forms.CharField(max_length=5000, label="Post an update", widget=forms.Textarea(attrs={"rows": 3, "placeholder": "What is happening? What is being done?"}))

    def clean_message(self):
        message = self.cleaned_data["message"].strip()
        if not message:
            raise forms.ValidationError("Please write an update.")
        return message


class LinkTicketForm(BootstrapFormMixin, forms.Form):
    ticket_number = forms.CharField(max_length=30, label="Ticket number", widget=forms.TextInput(attrs={"placeholder": "TKT-2030-000012"}))


class IncidentFilterForm(BootstrapFormMixin, forms.Form):
    q = forms.CharField(required=False, label="Search", widget=forms.TextInput(attrs={"placeholder": "Number, title, affected service"}))
    status = forms.ChoiceField(required=False)
    severity = forms.ChoiceField(required=False, choices=[("", "All severities")] + list(Incident.Severity.choices))
    owner = forms.ChoiceField(required=False)
    vendor = forms.ModelChoiceField(Vendor.objects.order_by("name"), required=False, empty_label="All vendors")

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["status"].choices = [("", "All statuses"), ("active", "Not resolved/closed")] + list(Incident.Status.choices)
        owners = User.objects.filter(owned_incidents__isnull=False)
        if user is not None and user.vendor_id:  # vendor users: only owners of their vendor's incidents (no staff list)
            owners = owners.filter(owned_incidents__vendor_id=user.vendor_id)
        owners = owners.distinct().order_by("username")
        self.fields["owner"].choices = [("", "Anyone"), ("me", "Me"), ("none", "Unassigned")] + [(str(u.pk), user_label(u)) for u in owners]
        if user is not None and user.vendor_id:
            del self.fields["vendor"]
