"""Ticket categories: list, create, edit, activate/deactivate (all audited). Moved out of views.py (technical audit
ARCH-004, Dec 2026); `tickets.views` re-exports them."""
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse_lazy
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, ListView, UpdateView

from apps.audit_logs.models import AuditAction
from apps.audit_logs.services import form_changes, log_action, log_changes
from apps.common.views import PermMixin

from .forms import CategoryForm
from .models import Category


class CategoryListView(PermMixin, ListView):
    permission_required = "tickets.view_category"
    template_name = "tickets/category_list.html"
    context_object_name = "categories"

    def get_queryset(self):
        return Category.objects.filter(parent__isnull=True).prefetch_related("children").order_by("name")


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
