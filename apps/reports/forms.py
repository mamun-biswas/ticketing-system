from datetime import timedelta

from django import forms
from django.utils import timezone

from apps.accounts.models import Department
from apps.common.forms import BootstrapFormMixin
from apps.tickets.forms import clean_category_filters, setup_category_filters, subcategory_filter_field
from apps.tickets.models import Category, Ticket
from apps.vendors.models import Vendor

from .services import MAX_RANGE_DAYS, STATUS_FILTER_CHOICES, default_range


def _date():
    return forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})


class ReportFilterForm(BootstrapFormMixin, forms.Form):
    """GET filters shared by all reports; each report keeps only the fields it uses."""

    date_from = forms.DateField(label="From", required=False, widget=_date())
    date_to = forms.DateField(label="To", required=False, widget=_date())
    mode = forms.ChoiceField(label="View", required=False, choices=[("monthly", "Months of a year"), ("yearly", "Years")])
    year = forms.TypedChoiceField(label="Year", required=False, coerce=int, empty_value=None)
    status = forms.ChoiceField(required=False, choices=[("", "All statuses"), *STATUS_FILTER_CHOICES])
    department = forms.ModelChoiceField(label="Requester department", required=False, queryset=Department.objects.none(),
                                        empty_label="All departments")
    category = forms.ModelChoiceField(required=False, queryset=Category.objects.none(), empty_label="All categories")
    subcategory = subcategory_filter_field()
    priority = forms.ChoiceField(required=False, choices=[("", "All priorities"), *Ticket.Priority.choices])
    vendor = forms.ModelChoiceField(required=False, queryset=Vendor.objects.none(), empty_label="All vendors")

    def __init__(self, *args, user, fields, **kwargs):
        super().__init__(*args, **kwargs)
        today = timezone.localdate()
        self.fields["year"].choices = [(y, str(y)) for y in range(today.year, today.year - 10, -1)]
        self.fields["department"].queryset = Department.objects.order_by("name")
        self.fields["category"].queryset = Category.objects.filter(parent__isnull=True).order_by("name")
        self.fields["vendor"].queryset = Vendor.objects.order_by("name")
        keep = set(fields)
        if "category" in keep:  # every report with a category filter also gets the sub-category filter
            keep.add("subcategory")
        if not (user.has_perm("vendors.view_vendor") or user.has_perm("reports.view_vendor_reports")):
            keep.discard("vendor")
        for name in list(self.fields):
            if name not in keep:
                del self.fields[name]
        setup_category_filters(self)
        start, end = default_range(today)
        self.defaults = {"date_from": start, "date_to": end, "mode": "monthly", "year": today.year}
        for name, value in self.defaults.items():
            if name in self.fields:
                self.fields[name].initial = value

    def clean(self):
        data = super().clean()
        for name, value in self.defaults.items():  # empty field -> default period
            if name in self.fields and not data.get(name):
                data[name] = value
        start, end = data.get("date_from"), data.get("date_to")
        if start and end:
            if start > end:
                self.add_error("date_to", "The end date must be on or after the start date.")
            elif (end - start) > timedelta(days=MAX_RANGE_DAYS):
                self.add_error("date_to", "Choose a period of at most five years.")
        return clean_category_filters(self, data)
