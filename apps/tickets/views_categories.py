"""Ticket categories: list, create, edit, activate/deactivate (all audited). Moved out of views.py (technical audit
ARCH-004, Dec 2026); `tickets.views` re-exports them."""
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse_lazy
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, ListView, UpdateView

from apps.audit_logs.models import AuditAction
from apps.audit_logs.services import form_changes, log_action, log_changes
from apps.common.views import PermMixin, unique_name_errors

from . import services
from .forms import CategoryForm
from .models import Category


class CategoryListView(PermMixin, ListView):
    permission_required = "tickets.view_category"
    template_name = "tickets/category_list.html"
    context_object_name = "categories"

    MAPPING_FILTERS = {"unmapped": "Not mapped", "attention": "Needs attention"}

    def get_queryset(self):
        return Category.objects.filter(parent__isnull=True).prefetch_related("children").order_by("name")

    def get_context_data(self, **kwargs):
        """Handling-department mapping per category (new-ticket alerts only) and the optional filter."""
        context = super().get_context_data(**kwargs)
        categories = context["categories"]
        everything = [c for parent in categories for c in [parent, *parent.children.all()]]
        status = services.category_handling_status(everything)
        for category in everything:
            category.handling = status[category.pk]
        wanted = self.request.GET.get("mapping", "")
        if wanted in self.MAPPING_FILTERS:
            def matches(c):
                h = c.handling
                return c.is_active and (h["source"] == "none" if wanted == "unmapped" else h["needs_attention"])
            for parent in categories:
                parent.shown_children = [c for c in parent.children.all() if matches(c)]
                parent.matches = matches(parent)
            context["categories"] = [p for p in categories if p.matches or p.shown_children]
        else:
            for parent in categories:
                parent.shown_children = list(parent.children.all())
            wanted = ""
        context.update(mapping_filter=wanted, mapping_filters=self.MAPPING_FILTERS,
                       unmapped_count=sum(1 for c in everything if c.is_active and status[c.pk]["source"] == "none"),
                       attention_count=sum(1 for c in everything if c.is_active and status[c.pk]["needs_attention"]),
                       alerts_by_department=getattr(settings, "NEW_TICKET_ALERTS_BY_DEPARTMENT", True))
        return context


class CategoryCreateView(PermMixin, CreateView):
    permission_required = "tickets.add_category"
    form_class = CategoryForm
    template_name = "tickets/category_form.html"
    success_url = reverse_lazy("tickets:category_list")

    def get_initial(self):
        initial = super().get_initial()
        if self.request.GET.get("parent", "").isdigit():
            initial["parent"] = int(self.request.GET["parent"])
        return initial

    @unique_name_errors
    def form_valid(self, form):
        changes = form_changes(form, creating=True)
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request, creating=True)
        messages.success(self.request, f"Category “{self.object}” was created.")
        return response

    def get_context_data(self, **kwargs):
        return super().get_context_data(title="New category", **kwargs)


class CategoryUpdateView(PermMixin, UpdateView):
    permission_required = "tickets.change_category"
    model = Category
    form_class = CategoryForm
    template_name = "tickets/category_form.html"
    success_url = reverse_lazy("tickets:category_list")

    @unique_name_errors
    def form_valid(self, form):
        changes = form_changes(form)
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request)
        messages.success(self.request, f"Category “{self.object}” was updated.")
        return response

    def get_context_data(self, **kwargs):
        return super().get_context_data(title=f"Edit {self.object}", **kwargs)


@login_required
@require_POST
def category_toggle_active(request, pk):
    if not request.user.has_perm("tickets.change_category"):
        raise PermissionDenied
    category = get_object_or_404(Category, pk=pk)
    category.is_active = not category.is_active
    category.save(update_fields=["is_active", "updated_at"])
    log_action(actor=request.user, action=AuditAction.ACTIVATE if category.is_active else AuditAction.DEACTIVATE,
               obj=category, changes={"is_active": [not category.is_active, category.is_active]}, request=request)
    messages.success(request, f"Category “{category}” was {'activated' if category.is_active else 'deactivated'}.")
    return redirect("tickets:category_list")
