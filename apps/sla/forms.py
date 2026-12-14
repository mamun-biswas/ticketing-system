from django import forms
from django.contrib.auth import get_user_model
from django.db.models import Q

from apps.common.forms import BootstrapFormMixin

from .models import WEEKDAY_CHOICES, EscalationRule, SLACalendar, SLAHoliday, SLAPolicy

User = get_user_model()
TIME = forms.TimeInput(format="%H:%M", attrs={"type": "time"})
DATE = forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})


class CalendarForm(BootstrapFormMixin, forms.ModelForm):
    working_days = forms.TypedMultipleChoiceField(choices=WEEKDAY_CHOICES, coerce=int, widget=forms.CheckboxSelectMultiple,
                                                  label="Working days")

    class Meta:
        model = SLACalendar
        fields = ["name", "working_days", "start_time", "end_time", "description", "is_active"]
        widgets = {"start_time": TIME, "end_time": TIME}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial["working_days"] = self.instance.weekdays

    def clean_working_days(self):
        days = self.cleaned_data["working_days"]
        if not days:
            raise forms.ValidationError("Select at least one working day.")
        return ",".join(str(d) for d in sorted(set(days)))


class HolidayForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = SLAHoliday
        fields = ["date", "name"]
        widgets = {"date": DATE}

    def __init__(self, *args, calendar, **kwargs):
        self.calendar = calendar
        super().__init__(*args, **kwargs)
        self.instance.calendar = calendar

    def clean_date(self):
        date = self.cleaned_data["date"]
        if SLAHoliday.objects.filter(calendar=self.calendar, date=date).exists():
            raise forms.ValidationError("This date is already a holiday in the calendar.")
        return date


class PolicyForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = SLAPolicy
        fields = ["name", "priority", "response_minutes", "resolution_minutes", "calendar", "pause_while_pending", "description", "is_active"]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["calendar"].queryset = SLACalendar.objects.filter(Q(is_active=True) | Q(pk=self.instance.calendar_id)).order_by("name")
        self.fields["calendar"].empty_label = "24x7 (every hour counts)"
        self.fields["response_minutes"].min_value = 1

    def clean(self):
        cd = super().clean()
        response, resolution = cd.get("response_minutes"), cd.get("resolution_minutes")
        if response is not None and response < 1:
            self.add_error("response_minutes", "Must be at least 1 minute.")
        if resolution is not None and resolution < 1:
            self.add_error("resolution_minutes", "Must be at least 1 minute.")
        if response and resolution and resolution < response:
            self.add_error("resolution_minutes", "The resolution time cannot be shorter than the response time.")
        priority, active = cd.get("priority"), cd.get("is_active")
        if priority and active:
            clash = SLAPolicy.objects.filter(priority=priority, is_active=True).exclude(pk=self.instance.pk)
            if clash.exists():
                self.add_error("priority", f"“{clash.first().name}” is already the active policy for this priority. Deactivate it first.")
        return cd


class RuleForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = EscalationRule
        fields = ["metric", "level", "at_percent", "notify_assignee", "notify_managers", "notify_vendor", "notify_user", "is_active"]

    def __init__(self, *args, policy, **kwargs):
        self.policy = policy
        super().__init__(*args, **kwargs)
        self.instance.policy = policy
        self.fields["notify_user"].queryset = User.objects.filter(is_active=True, vendor__isnull=True).order_by("username")
        self.fields["notify_user"].label_from_instance = lambda u: f"{u.display_name} ({u.username})"
        self.fields["notify_user"].empty_label = "— Nobody in particular —"

    def clean(self):
        cd = super().clean()
        metric, level, percent = cd.get("metric"), cd.get("level"), cd.get("at_percent")
        if percent is not None and not 1 <= percent <= 1000:
            self.add_error("at_percent", "Enter a percentage between 1 and 1000.")
        if level is not None and level < 1:
            self.add_error("level", "The level must be at least 1.")
        if not (cd.get("notify_assignee") or cd.get("notify_managers") or cd.get("notify_vendor") or cd.get("notify_user")):
            raise forms.ValidationError("Choose at least one person or group to notify.")
        others = EscalationRule.objects.filter(policy=self.policy, metric=metric).exclude(pk=self.instance.pk)
        if level is not None and others.filter(level=level).exists():
            self.add_error("level", "This policy already has a rule with this level for this target.")
        if percent is not None and others.filter(at_percent=percent).exists():
            self.add_error("at_percent", "This policy already has a rule at this percentage for this target.")
        return cd
