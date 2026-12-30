from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Min, Prefetch, Q
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.functional import cached_property
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DetailView, ListView, UpdateView

from apps.audit_logs.models import AuditAction
from apps.audit_logs.services import form_changes, log_action, log_changes
from apps.common import file_views
from apps.common.stored_files import atomic_with_files
from apps.common.views import PageSizeMixin, PermMixin, SortMixin, filter_chips, querystring_without_page

from . import services
from .forms import (ContractFilterForm, VendorContactForm, VendorContractForm, VendorDocumentForm, VendorFilterForm,
                    VendorForm, VendorServiceForm)
from .models import Vendor, VendorContact, VendorContract, VendorService

PAGE_SIZE = 20
VENDOR_SORTS = {"name": ("name",), "status": ("status", "name"), "created": ("created_at", "name")}
CONTRACT_SORTS = {"end": ("end_date", "contract_no"), "number": ("contract_no",), "vendor": ("vendor__name", "end_date"),
                  "value": ("value", "contract_no")}


# ------------------------------------------------------------------ vendors
class VendorListView(PermMixin, PageSizeMixin, SortMixin, ListView):
    permission_required = "vendors.view_vendor"
    sorts = VENDOR_SORTS
    default_sort = "name"
    template_name = "vendors/vendor_list.html"
    context_object_name = "vendors"

    def get_queryset(self):
        today = timezone.localdate()
        active_contract = Q(contracts__status=VendorContract.Status.ACTIVE)
        qs = Vendor.objects.annotate(
            active_contracts=Count("contracts", filter=active_contract & Q(contracts__end_date__gte=today), distinct=True),
            next_expiry=Min("contracts__end_date", filter=active_contract & Q(contracts__end_date__gte=today)),
            service_count=Count("services", filter=Q(services__is_active=True), distinct=True),
        ).prefetch_related(Prefetch("contacts", queryset=VendorContact.objects.filter(is_primary=True, is_active=True),
                                    to_attr="primary_contacts"))
        self.filter_form = VendorFilterForm(self.request.GET)
        if self.filter_form.is_valid():
            cd = self.filter_form.cleaned_data
            if cd["q"]:
                q = cd["q"].strip()
                qs = qs.filter(Q(name__icontains=q) | Q(registration_no__icontains=q) | Q(contacts__name__icontains=q)
                               | Q(services__name__icontains=q)).distinct()
            if cd["status"]:
                qs = qs.filter(status=cd["status"])
        return self.apply_sort(qs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        params = self.request.GET.copy()
        params.pop("page", None)
        sort_urls = self.sort_urls()
        chips = filter_chips(self.request, self.filter_form, ("q", "status"))
        status_counts = dict(Vendor.objects.values_list("status").annotate(n=Count("pk")).order_by())
        ctx.update(filter_form=self.filter_form, sort=self.sort, sort_urls=sort_urls,
                   querystring=querystring_without_page(self.request), warning_date=timezone.localdate() + timedelta(days=30),
                   filter_chips=chips, has_filters=bool(chips),
                   status_links=self._status_links(status_counts))
        return ctx

    def _status_links(self, counts):
        """Quick views by status: (value, label, count, url, active)."""
        params = self.request.GET.copy()
        params.pop("page", None)
        current = self.request.GET.get("status", "")
        links = []
        for value, label in [("", "All")] + list(Vendor.Status.choices):
            p = params.copy()
            p.pop("status", None)
            if value:
                p["status"] = value
            count = sum(counts.values()) if not value else counts.get(value, 0)
            links.append((value, label, count, "?" + p.urlencode(), current == value))
        return links


class VendorDetailView(PermMixin, DetailView):
    permission_required = "vendors.view_vendor"
    model = Vendor
    template_name = "vendors/vendor_detail.html"
    context_object_name = "vendor"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user, vendor = self.request.user, self.object
        if user.has_perm("vendors.view_vendorcontact"):
            ctx["contacts"] = vendor.contacts.all()
        if user.has_perm("vendors.view_vendorservice"):
            ctx["services"] = vendor.services.order_by("-is_active", "name")
        if user.has_perm("vendors.view_vendorcontract"):
            ctx["contracts"] = list(vendor.contracts.all())
            running = [c for c in ctx["contracts"] if c.effective_status == VendorContract.Status.ACTIVE]
            ctx["running_contracts"] = len(running)
            ctx["next_end"] = min(running, key=lambda c: c.end_date) if running else None
        if user.has_perm("vendors.view_vendordocument"):
            docs = services.visible_documents(user).filter(vendor=vendor)
            ctx["show_archived"] = self.request.GET.get("archived") == "1"
            ctx["archived_count"] = docs.filter(is_active=False).count()
            ctx["documents"] = docs if ctx["show_archived"] else docs.filter(is_active=True)
        if user.has_perm("audit_logs.view_auditlog"):
            ctx["recent_activity"] = services.vendor_activity(vendor)
        return ctx


class VendorCreateView(PermMixin, CreateView):
    permission_required = "vendors.add_vendor"
    form_class = VendorForm
    template_name = "vendors/child_form.html"

    def form_valid(self, form):
        changes = form_changes(form, creating=True)
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request, creating=True)
        messages.success(self.request, f"Vendor “{self.object.name}” was created.")
        return response

    def get_success_url(self):
        return reverse("vendors:vendor_detail", args=[self.object.pk])

    def get_context_data(self, **kwargs):
        return super().get_context_data(title="New vendor", back_url=reverse("vendors:vendor_list"), record_label="vendor", **kwargs)


class VendorUpdateView(PermMixin, UpdateView):
    permission_required = "vendors.change_vendor"
    model = Vendor
    form_class = VendorForm
    template_name = "vendors/child_form.html"

    def form_valid(self, form):
        changes = form_changes(form)
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request)
        messages.success(self.request, f"Vendor “{self.object.name}” was updated.")
        return response

    def get_success_url(self):
        return reverse("vendors:vendor_detail", args=[self.object.pk])

    def get_context_data(self, **kwargs):
        return super().get_context_data(title=f"Edit {self.object.name}", back_url=self.get_success_url(), record_label="vendor", **kwargs)


# ------------------------------------------------------------------ child records (contact / service / contract / document)
class ChildCreateView(PermMixin, CreateView):
    """Create a record that belongs to the vendor in the URL (`<pk>`)."""
    template_name = "vendors/child_form.html"
    label = "record"
    title = "New record"
    audit_exclude = ()

    @cached_property
    def vendor(self):
        return get_object_or_404(Vendor, pk=self.kwargs["pk"])

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["vendor"] = self.vendor
        return kwargs

    def extra_changes(self, form):
        return {}

    def form_valid(self, form):
        changes = {**form_changes(form, creating=True, exclude=self.audit_exclude), **self.extra_changes(form)}
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request, creating=True)
        self.after_save(form)
        messages.success(self.request, f"{self.label.capitalize()} “{self.display(self.object)}” was added.")
        return response

    def after_save(self, form):
        pass

    def display(self, obj):
        return getattr(obj, "name", None) or getattr(obj, "title", str(obj))

    def get_success_url(self):
        return reverse("vendors:vendor_detail", args=[self.vendor.pk])

    def get_context_data(self, **kwargs):
        return super().get_context_data(title=f"{self.title} - {self.vendor.name}", back_url=self.get_success_url(),
                                        parent_vendor=self.vendor, record_label=self.label, **kwargs)


class ChildUpdateView(PermMixin, UpdateView):
    template_name = "vendors/child_form.html"
    label = "record"
    audit_exclude = ()

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["vendor"] = self.object.vendor
        return kwargs

    def form_valid(self, form):
        changes = form_changes(form, exclude=self.audit_exclude)
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request)
        self.after_save(form)
        messages.success(self.request, f"{self.label.capitalize()} was updated.")
        return response

    def after_save(self, form):
        pass

    def get_success_url(self):
        return reverse("vendors:vendor_detail", args=[self.object.vendor_id])

    def get_context_data(self, **kwargs):
        return super().get_context_data(title=f"Edit {self.label} - {self.object.vendor.name}", back_url=self.get_success_url(),
                                        parent_vendor=self.object.vendor, record_label=self.label, **kwargs)


def _log_demoted(form, request):
    for contact in getattr(form, "demoted", []):
        log_action(actor=request.user, action=AuditAction.UPDATE, obj=contact,
                   changes={"is_primary": [True, False]}, request=request)


class ContactCreateView(ChildCreateView):
    permission_required = "vendors.add_vendorcontact"
    form_class = VendorContactForm
    label, title = "contact", "New contact"

    def after_save(self, form):
        _log_demoted(form, self.request)


class ContactUpdateView(ChildUpdateView):
    permission_required = "vendors.change_vendorcontact"
    model = VendorContact
    form_class = VendorContactForm
    label = "contact"

    def after_save(self, form):
        _log_demoted(form, self.request)


class ServiceCreateView(ChildCreateView):
    permission_required = "vendors.add_vendorservice"
    form_class = VendorServiceForm
    label, title = "service", "New service"


class ServiceUpdateView(ChildUpdateView):
    permission_required = "vendors.change_vendorservice"
    model = VendorService
    form_class = VendorServiceForm
    label = "service"


class ContractCreateView(ChildCreateView):
    permission_required = "vendors.add_vendorcontract"
    form_class = VendorContractForm
    label, title = "contract", "New contract"

    def display(self, obj):
        return obj.contract_no


class ContractUpdateView(ChildUpdateView):
    permission_required = "vendors.change_vendorcontract"
    model = VendorContract
    form_class = VendorContractForm
    label = "contract"

    def get_success_url(self):
        return reverse("vendors:contract_detail", args=[self.object.pk])


# The file is checked and scanned before the transaction starts; document and audit entry are saved together (DB-009).
@method_decorator(transaction.non_atomic_requests, name="dispatch")
class DocumentCreateView(ChildCreateView):
    permission_required = "vendors.add_vendordocument"
    form_class = VendorDocumentForm
    label, title = "document", "Upload document"
    audit_exclude = ("file",)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        return kwargs

    def form_valid(self, form):
        with atomic_with_files():
            return super().form_valid(form)

    def extra_changes(self, form):
        info = form.upload_info
        return {"file": [None, info.display_name], "size_bytes": [None, info.size]}


class DocumentUpdateView(ChildUpdateView):
    permission_required = "vendors.change_vendordocument"
    form_class = VendorDocumentForm
    label = "document"

    def get_queryset(self):
        return services.visible_documents(self.request.user)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["user"] = self.request.user
        kwargs["creating"] = False
        return kwargs


def _toggle(request, obj, perm_label):
    obj.is_active = not obj.is_active
    obj.save(update_fields=["is_active", "updated_at"])
    log_action(actor=request.user, action=AuditAction.ACTIVATE if obj.is_active else AuditAction.DEACTIVATE,
               obj=obj, changes={"is_active": [not obj.is_active, obj.is_active]}, request=request)
    messages.success(request, f"{perm_label} was {'activated' if obj.is_active else 'deactivated'}.")


@login_required
@require_POST
def contact_toggle_active(request, pk):
    if not request.user.has_perm("vendors.change_vendorcontact"):
        raise PermissionDenied
    contact = get_object_or_404(VendorContact, pk=pk)
    if contact.is_active and contact.is_primary:
        messages.error(request, "Choose another primary contact before deactivating the primary contact.")
    else:
        _toggle(request, contact, "Contact")
    return redirect("vendors:vendor_detail", pk=contact.vendor_id)


@login_required
@require_POST
def service_toggle_active(request, pk):
    if not request.user.has_perm("vendors.change_vendorservice"):
        raise PermissionDenied
    service = get_object_or_404(VendorService, pk=pk)
    _toggle(request, service, "Service")
    return redirect("vendors:vendor_detail", pk=service.vendor_id)


@login_required
@require_POST
def document_toggle_active(request, pk):
    if not request.user.has_perm("vendors.change_vendordocument"):
        raise PermissionDenied
    doc = get_object_or_404(services.visible_documents(request.user), pk=pk)
    _toggle(request, doc, "Document")
    return redirect("vendors:vendor_detail", pk=doc.vendor_id)


# ------------------------------------------------------------------ contracts
class ContractListView(PermMixin, PageSizeMixin, SortMixin, ListView):
    permission_required = "vendors.view_vendorcontract"
    sorts = CONTRACT_SORTS
    default_sort = "-end"
    template_name = "vendors/contract_list.html"
    context_object_name = "contracts"

    def get_queryset(self):
        qs = VendorContract.objects.select_related("vendor")
        self.filter_form = ContractFilterForm(self.request.GET)
        today = timezone.localdate()
        if self.filter_form.is_valid():
            cd = self.filter_form.cleaned_data
            if cd["q"]:
                q = cd["q"].strip()
                qs = qs.filter(Q(contract_no__icontains=q) | Q(title__icontains=q) | Q(vendor__name__icontains=q))
            if cd["vendor"]:
                qs = qs.filter(vendor=cd["vendor"])
            status = cd["status"]
            if status == "expired":
                qs = qs.filter(status="active", end_date__lt=today)
            elif status == "active":
                qs = qs.filter(status="active", end_date__gte=today)
            elif status:
                qs = qs.filter(status=status)
            if cd["expiring"]:
                qs = qs.filter(status="active", end_date__gte=today, end_date__lte=today + timedelta(days=int(cd["expiring"])))
        return self.apply_sort(qs)

    def get_context_data(self, **kwargs):
        params = self.request.GET.copy()
        params.pop("page", None)
        sort_urls = self.sort_urls()
        today = timezone.localdate()
        active = VendorContract.objects.filter(status="active")
        chips = filter_chips(self.request, self.filter_form, ("q", "vendor", "status", "expiring"))
        return super().get_context_data(
            filter_form=self.filter_form, querystring=querystring_without_page(self.request), sort=self.sort, sort_urls=sort_urls,
            filter_chips=chips, has_filters=bool(chips),
            summary={"active": active.filter(end_date__gte=today).count(),
                     "expiring": active.filter(end_date__gte=today, end_date__lte=today + timedelta(days=30)).count(),
                     "expired": active.filter(end_date__lt=today).count(),
                     "draft": VendorContract.objects.filter(status="draft").count()},
            **kwargs)


class ContractDetailView(PermMixin, DetailView):
    permission_required = "vendors.view_vendorcontract"
    queryset = VendorContract.objects.select_related("vendor")
    template_name = "vendors/contract_detail.html"
    context_object_name = "contract"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        if self.request.user.has_perm("vendors.view_vendordocument"):
            ctx["documents"] = services.visible_documents(self.request.user).filter(contract=self.object, is_active=True)
        return ctx


# ------------------------------------------------------------------ protected download
def _visible_document(request, pk):
    """A document the user may open (permission + confidential rule at queryset level; hidden = 404)."""
    if not request.user.has_perm("vendors.view_vendordocument"):
        raise PermissionDenied
    return get_object_or_404(services.visible_documents(request.user), pk=pk)


@login_required
def document_preview(request, pk):
    """View a document without downloading it: same access checks and audit as a download (`mode: preview`);
    the response is built by apps/common/file_views.py (shared with ticket and article attachments)."""
    doc = _visible_document(request, pk)
    name = doc.original_name
    file_views.previewable(name)
    path = file_views.stored_path(doc.file)
    response = file_views.preview_response(request, path=path, name=name, cache_key=f"vendor-document-{doc.pk}",
                                           download_url=reverse("vendors:document_download", args=[doc.pk]))
    log_action(actor=request.user, action=AuditAction.DOWNLOAD, obj=doc,
               changes={"file": [None, name], "mode": [None, "preview"]}, request=request)
    return response


@login_required
def document_download(request, pk):
    """The only way to get a stored file: permission-checked, confidential-aware, audited."""
    doc = _visible_document(request, pk)
    # the shared helper (same as ticket and article attachments) opens the file - 404 if missing - and sets the
    # download headers; it used to be repeated here (audit CODE-003, Dec 2026)
    response = file_views.download_response(doc.file, doc.original_name)
    log_action(actor=request.user, action=AuditAction.DOWNLOAD, obj=doc,
               changes={"file": [None, doc.original_name]}, request=request)
    return response
