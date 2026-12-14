import uuid
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.validators import URLValidator
from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Lower
from django.utils import timezone

from apps.accounts.models import phone_validator
from apps.common.models import TimeStampedModel

http_url_validator = URLValidator(schemes=["http", "https"])
EXPIRY_WARNING_DAYS = 30


class Vendor(TimeStampedModel):
    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        INACTIVE = "inactive", "Inactive"
        SUSPENDED = "suspended", "Suspended"
        TERMINATED = "terminated", "Terminated"

    name = models.CharField(max_length=200)
    registration_no = models.CharField("Registration / trade licence no.", max_length=60, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.ACTIVE)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=20, blank=True, validators=[phone_validator])
    website = models.URLField(blank=True, validators=[http_url_validator])
    address = models.TextField(blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["name"]
        permissions = [("view_confidential_document", "Can view confidential vendor documents")]
        indexes = [models.Index(fields=["status"], name="vendor_status_idx")]
        constraints = [
            models.UniqueConstraint(Lower("name"), name="uniq_vendor_name_ci",
                                    violation_error_message="A vendor with this name already exists."),
            models.UniqueConstraint(fields=["registration_no"], condition=~Q(registration_no=""),
                                    name="uniq_vendor_registration_no",
                                    violation_error_message="A vendor with this registration number already exists."),
        ]

    def __str__(self):
        return self.name


class VendorContact(TimeStampedModel):
    vendor = models.ForeignKey(Vendor, on_delete=models.CASCADE, related_name="contacts")
    name = models.CharField(max_length=150)
    designation = models.CharField(max_length=100, blank=True)
    phone = models.CharField(max_length=20, blank=True, validators=[phone_validator])
    email = models.EmailField(blank=True)
    is_primary = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["-is_primary", "name"]
        constraints = [
            models.UniqueConstraint(fields=["vendor"], condition=Q(is_primary=True),
                                    name="uniq_primary_contact_per_vendor"),
        ]

    def __str__(self):
        return f"{self.name} ({self.vendor.name})"


class VendorService(TimeStampedModel):
    vendor = models.ForeignKey(Vendor, on_delete=models.CASCADE, related_name="services")
    name = models.CharField(max_length=150)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(F("vendor"), Lower("name"), name="uniq_vendor_service_name_ci",
                                    violation_error_message="This vendor already has a service with this name."),
        ]

    def __str__(self):
        return f"{self.name} ({self.vendor.name})"


class VendorContract(TimeStampedModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        TERMINATED = "terminated", "Terminated"

    vendor = models.ForeignKey(Vendor, on_delete=models.PROTECT, related_name="contracts")
    contract_no = models.CharField(max_length=60)
    title = models.CharField(max_length=200)
    start_date = models.DateField()
    end_date = models.DateField()
    value = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    currency = models.CharField(max_length=3, default="BDT")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)
    description = models.TextField(blank=True)

    class Meta:
        ordering = ["-end_date", "contract_no"]
        indexes = [
            models.Index(fields=["vendor", "status"], name="contract_vendor_status_idx"),
            models.Index(fields=["status", "end_date"], name="contract_status_end_idx"),
        ]
        constraints = [
            models.UniqueConstraint(Lower("contract_no"), name="uniq_contract_no_ci",
                                    violation_error_message="A contract with this number already exists."),
            models.CheckConstraint(condition=Q(end_date__gte=F("start_date")), name="contract_end_after_start",
                                   violation_error_message="End date cannot be before the start date."),
            models.CheckConstraint(condition=Q(value__isnull=True) | Q(value__gte=0), name="contract_value_non_negative"),
        ]

    def __str__(self):
        return f"{self.contract_no} - {self.title}"

    @property
    def is_expired(self):
        return self.status == self.Status.ACTIVE and self.end_date < timezone.localdate()

    @property
    def effective_status(self):
        """Stored status, except an active contract past its end date is shown as 'expired'."""
        return "expired" if self.is_expired else self.status

    @property
    def effective_status_label(self):
        return "Expired" if self.is_expired else self.get_status_display()

    @property
    def is_expiring_soon(self):
        today = timezone.localdate()
        return (self.status == self.Status.ACTIVE
                and today <= self.end_date <= today + timedelta(days=EXPIRY_WARNING_DAYS))

    @property
    def days_to_expiry(self):
        return (self.end_date - timezone.localdate()).days


def vendor_document_path(instance, filename):
    """Random file name under a per-vendor folder; the original name is stored in the database."""
    return f"vendor_documents/{instance.vendor_id}/{uuid.uuid4().hex}{Path(filename).suffix.lower()}"


class VendorDocument(TimeStampedModel):
    class DocType(models.TextChoices):
        CONTRACT = "contract", "Contract / agreement"
        SLA = "sla", "SLA / service terms"
        INVOICE = "invoice", "Invoice / payment"
        CERTIFICATE = "certificate", "Certificate / licence"
        REPORT = "report", "Report"
        OTHER = "other", "Other"

    vendor = models.ForeignKey(Vendor, on_delete=models.PROTECT, related_name="documents")
    contract = models.ForeignKey(VendorContract, null=True, blank=True, on_delete=models.PROTECT,
                                 related_name="documents")
    title = models.CharField(max_length=200)
    doc_type = models.CharField("Type", max_length=12, choices=DocType.choices, default=DocType.OTHER)
    description = models.TextField(blank=True)
    file = models.FileField(upload_to=vendor_document_path, max_length=255)
    original_name = models.CharField(max_length=255)
    content_type = models.CharField(max_length=120)
    size = models.PositiveIntegerField()
    is_confidential = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)  # inactive = archived (hidden from default list)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                    on_delete=models.SET_NULL, related_name="+")

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["vendor", "is_active"], name="vendordoc_vendor_active_idx")]

    def __str__(self):
        return f"{self.title} ({self.vendor.name})"
