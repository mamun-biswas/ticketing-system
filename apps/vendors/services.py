"""Vendor business helpers."""
from django.contrib.contenttypes.models import ContentType
from django.db.models import Q

from apps.audit_logs.models import AuditLog

from .models import Vendor, VendorContact, VendorContract, VendorDocument, VendorService


def visible_documents(user):
    """Documents the user may see. Confidential ones need `vendors.view_confidential_document`."""
    qs = VendorDocument.objects.select_related("vendor", "contract", "uploaded_by")
    if not user.has_perm("vendors.view_confidential_document"):
        qs = qs.filter(is_confidential=False)
    return qs


def vendor_activity(vendor, limit=15):
    """Recent audit entries for the vendor and its contacts, services, contracts and documents."""
    def ct(model):
        return ContentType.objects.get_for_model(model)

    query = Q(content_type=ct(Vendor), object_id=str(vendor.pk))
    for model, related in ((VendorContact, vendor.contacts), (VendorService, vendor.services),
                           (VendorContract, vendor.contracts), (VendorDocument, vendor.documents)):
        ids = [str(pk) for pk in related.values_list("pk", flat=True)]
        if ids:
            query |= Q(content_type=ct(model), object_id__in=ids)
    return AuditLog.objects.filter(query).select_related("content_type")[:limit]
