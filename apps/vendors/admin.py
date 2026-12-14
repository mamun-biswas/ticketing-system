from django.contrib import admin

from apps.audit_logs.admin_mixins import AuditedAdminMixin

from .models import Vendor, VendorContact, VendorContract, VendorDocument, VendorService


@admin.register(Vendor)
class VendorAdmin(AuditedAdminMixin, admin.ModelAdmin):
    list_display = ("name", "status", "registration_no", "email", "phone")
    list_filter = ("status",)
    search_fields = ("name", "registration_no")


@admin.register(VendorContact)
class VendorContactAdmin(AuditedAdminMixin, admin.ModelAdmin):
    list_display = ("name", "vendor", "phone", "email", "is_primary", "is_active")
    search_fields = ("name", "vendor__name")


@admin.register(VendorService)
class VendorServiceAdmin(AuditedAdminMixin, admin.ModelAdmin):
    list_display = ("name", "vendor", "is_active")
    search_fields = ("name", "vendor__name")


@admin.register(VendorContract)
class VendorContractAdmin(AuditedAdminMixin, admin.ModelAdmin):
    list_display = ("contract_no", "title", "vendor", "start_date", "end_date", "status")
    list_filter = ("status",)
    search_fields = ("contract_no", "title", "vendor__name")


@admin.register(VendorDocument)
class VendorDocumentAdmin(AuditedAdminMixin, admin.ModelAdmin):
    """Uploads are only possible in the application (validated); the admin can review and archive."""
    list_display = ("title", "vendor", "doc_type", "original_name", "is_confidential", "is_active")
    readonly_fields = ("file", "original_name", "content_type", "size", "uploaded_by")
    search_fields = ("title", "vendor__name", "original_name")

    def has_add_permission(self, request):
        return False
