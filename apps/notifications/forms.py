from django import forms

from apps.common.forms import BootstrapFormMixin

from .models import NotificationPreference


class PreferenceForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = NotificationPreference
        fields = ["email_enabled", "email_assigned", "email_status", "email_comments", "email_new_tickets", "email_sla", "email_incidents", "email_knowledge"]
