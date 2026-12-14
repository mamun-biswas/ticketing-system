from django import forms
from django.utils import timezone

from apps.common.forms import BootstrapFormMixin
from apps.common.uploads import validate_upload

from .models import Vendor, VendorContact, VendorContract, VendorDocument, VendorService

DATE = forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})
CURRENCIES = [(c, c) for c in ("BDT", "USD", "EUR", "GBP", "INR")]


class VendorForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = Vendor
        fields = ["name", "registration_no", "status", "email", "phone", "website", "address", "notes"]
        widgets = {"address": forms.Textarea(attrs={"rows": 3}), "notes": forms.Textarea(attrs={"rows": 3})}

    def clean_name(self):
        return self.cleaned_data["name"].strip()

    def clean_registration_no(self):
        return self.cleaned_data["registration_no"].strip()


class _VendorChildForm(BootstrapFormMixin, forms.ModelForm):
    """Base for forms of records that belong to a vendor (vendor comes from the URL, not the form)."""

    def __init__(self, *args, vendor, **kwargs):
        self.vendor = vendor
        super().__init__(*args, **kwargs)
        self.instance.vendor = vendor


class VendorContactForm(_VendorChildForm):
    class Meta:
        model = VendorContact
        fields = ["name", "designation", "phone", "email", "is_primary", "is_active"]

    demoted = ()

    def clean(self):
        cd = super().clean()
        if not cd.get("phone") and not cd.get("email"):
            raise forms.ValidationError("Provide at least a phone number or an email address.")
        if cd.get("is_primary") and not cd.get("is_active"):
            self.add_error("is_primary", "An inactive contact cannot be the primary contact.")
        return cd

    def save(self, commit=True):
        self.demoted = []
        if self.cleaned_data.get("is_primary"):
            others = VendorContact.objects.filter(vendor=self.vendor, is_primary=True).exclude(pk=self.instance.pk)
            self.demoted = list(others)
            others.update(is_primary=False, updated_at=timezone.now())
        return super().save(commit)


class VendorServiceForm(_VendorChildForm):
    class Meta:
        model = VendorService
        fields = ["name", "description", "is_active"]
        widgets = {"description": forms.Textarea(attrs={"rows": 3})}

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        dup = VendorService.objects.filter(vendor=self.vendor, name__iexact=name).exclude(pk=self.instance.pk)
        if dup.exists():
            raise forms.ValidationError("This vendor already has a service with this name.")
        return name


class VendorContractForm(_VendorChildForm):
    currency = forms.ChoiceField(choices=CURRENCIES, initial="BDT")

    class Meta:
        model = VendorContract
        fields = ["contract_no", "title", "start_date", "end_date", "value", "currency", "status", "description"]
        widgets = {"start_date": DATE, "end_date": DATE, "description": forms.Textarea(attrs={"rows": 3})}

    def clean_contract_no(self):
        return self.cleaned_data["contract_no"].strip()

    def clean_value(self):
        value = self.cleaned_data.get("value")
        if value is not None and value < 0:
            raise forms.ValidationError("The contract value cannot be negative.")
        return value

    def clean(self):
        cd = super().clean()
        start, end = cd.get("start_date"), cd.get("end_date")
        if start and end and end < start:
            self.add_error("end_date", "End date cannot be before the start date.")
        return cd


class VendorDocumentForm(_VendorChildForm):
    file = forms.FileField(required=True, help_text="PDF, Word, Excel, PowerPoint, image (PNG/JPG), TXT or CSV. Max 10 MB.")

    class Meta:
        model = VendorDocument
        fields = ["title", "doc_type", "contract", "is_confidential", "description", "file"]
        widgets = {"description": forms.Textarea(attrs={"rows": 3})}

    def __init__(self, *args, vendor, user, creating=True, **kwargs):
        super().__init__(*args, vendor=vendor, **kwargs)
        self.user = user
        self.creating = creating
        self.upload_info = None
        self.fields["contract"].queryset = vendor.contracts.order_by("-end_date")
        self.fields["contract"].empty_label = "— Not linked to a contract —"
        if not user.has_perm("vendors.view_confidential_document"):
            del self.fields["is_confidential"]
        if not creating:
            del self.fields["file"]

    def clean_file(self):
        uploaded = self.cleaned_data["file"]
        self.upload_info = validate_upload(uploaded)
        return uploaded

    def save(self, commit=True):
        doc = super().save(commit=False)
        if self.creating:
            doc.original_name = self.upload_info.display_name
            doc.content_type = self.upload_info.content_type
            doc.size = self.upload_info.size
            doc.uploaded_by = self.user
        if commit:
            doc.save()
        return doc


class VendorFilterForm(BootstrapFormMixin, forms.Form):
    q = forms.CharField(required=False, label="Search", widget=forms.TextInput(attrs={"placeholder": "Name, registration no., contact, service"}))
    status = forms.ChoiceField(required=False, choices=[("", "All statuses")] + list(Vendor.Status.choices))


class ContractFilterForm(BootstrapFormMixin, forms.Form):
    q = forms.CharField(required=False, label="Search", widget=forms.TextInput(attrs={"placeholder": "Contract no., title, vendor"}))
    vendor = forms.ModelChoiceField(Vendor.objects.order_by("name"), required=False, empty_label="All vendors")
    status = forms.ChoiceField(required=False, choices=[
        ("", "All statuses"), ("draft", "Draft"), ("active", "Active"), ("expired", "Expired"), ("terminated", "Terminated")])
    expiring = forms.ChoiceField(required=False, label="Expiring within", choices=[
        ("", "Any time"), ("30", "30 days"), ("60", "60 days"), ("90", "90 days")])
