from collections import OrderedDict

from django.contrib import messages
from django.contrib.auth import views as auth_views
from django.contrib.auth.decorators import login_required, permission_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.models import Group
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse, reverse_lazy
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DetailView, ListView, UpdateView, View

from apps.audit_logs.models import AuditAction, AuditLog
from apps.audit_logs.services import form_changes, log_action, log_changes

from . import services
from .forms import (DepartmentFilterForm, DepartmentForm, ProfileForm, RoleDeleteForm, RoleForm, StyledPasswordChangeForm,
                    StyledSetPasswordForm, UserCreateForm, UserFilterForm, UserUpdateForm, audience_choices,
                    permission_label)
from .models import Department, User
from .roles import ROLE_DESCRIPTIONS

PAGE_SIZE = 20

from apps.common.views import PageSizeMixin, PermMixin, SortMixin, filter_chips  # noqa: E402
from apps.common.views import querystring_without_page as _querystring  # noqa: E402


# ---------------------------------------------------------------- profile
@login_required
def profile(request):
    form = ProfileForm(request.POST or None, instance=request.user)
    if request.method == "POST" and form.is_valid():
        changes = form_changes(form)
        form.save()
        log_changes(actor=request.user, obj=request.user, changes=changes, request=request)
        messages.success(request, "Your profile was updated.")
        return redirect("accounts:profile")
    return render(request, "accounts/profile.html", {"form": form})


class PasswordChangeView(LoginRequiredMixin, auth_views.PasswordChangeView):
    template_name = "accounts/password_change.html"
    form_class = StyledPasswordChangeForm
    success_url = reverse_lazy("accounts:profile")

    def dispatch(self, request, *args, **kwargs):
        self.required = getattr(request.user, "must_change_password", False)  # before the form clears it
        return super().dispatch(request, *args, **kwargs)

    def get_template_names(self):
        return ["accounts/password_change_required.html"] if self.required else [self.template_name]

    def get_success_url(self):
        """After a mandatory change: on to the page that was asked for (only inside the application), or the dashboard."""
        if not self.required:
            return super().get_success_url()
        wanted = self.request.GET.get("next", "")
        safe = url_has_allowed_host_and_scheme(wanted, allowed_hosts={self.request.get_host()}, require_https=self.request.is_secure())
        return wanted if safe else reverse("dashboard:home")

    def form_valid(self, form):
        response = super().form_valid(form)
        log_action(actor=self.request.user, action=AuditAction.PASSWORD_CHANGE, obj=self.request.user, request=self.request)
        messages.success(self.request, "Your password was changed.")
        return response


# ---------------------------------------------------------------- users
USER_SORTS = {
    "username": ("username",),
    "name": ("last_name", "first_name", "username"),
    "department": ("department__name", "username"),
    "status": ("is_active", "username"),
    "last_login": ("last_login", "username"),
}


class UserListView(PermMixin, PageSizeMixin, SortMixin, ListView):
    permission_required = "accounts.view_user"
    sorts = USER_SORTS
    default_sort = "username"
    template_name = "accounts/user_list.html"
    context_object_name = "users"

    def get_queryset(self):
        qs = services.visible_users(self.request.user).select_related("department", "vendor").prefetch_related("groups")
        self.filter_form = UserFilterForm(self.request.GET)
        if self.filter_form.is_valid():
            cd = self.filter_form.cleaned_data
            if cd["q"]:
                q = cd["q"].strip()
                qs = qs.filter(Q(username__icontains=q) | Q(first_name__icontains=q) | Q(last_name__icontains=q)
                               | Q(email__icontains=q) | Q(employee_id__icontains=q))
            if cd["department"]:
                qs = qs.filter(department=cd["department"])
            if cd["role"]:
                qs = qs.filter(groups=cd["role"])
            if cd["vendor"]:
                qs = qs.filter(vendor=cd["vendor"])
            if cd["status"]:
                qs = qs.filter(is_active=cd["status"] == "active")
        return self.apply_sort(qs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        params = self.request.GET.copy()
        params.pop("page", None)
        sort_urls = self.sort_urls()
        chips = filter_chips(self.request, self.filter_form, ("q", "department", "role", "vendor"))
        visible = services.visible_users(self.request.user)
        counts = {"": visible.count(), "active": visible.filter(is_active=True).count(),
                  "inactive": visible.filter(is_active=False).count()}
        status_links = []
        for value, label in (("", "All"), ("active", "Active"), ("inactive", "Inactive")):
            p = params.copy()
            p.pop("status", None)
            if value:
                p["status"] = value
            status_links.append((value, label, counts[value], "?" + p.urlencode(), self.request.GET.get("status", "") == value))
        ctx.update(filter_form=self.filter_form, sort=self.sort, sort_urls=sort_urls,
                   querystring=_querystring(self.request),
                   total=ctx["paginator"].count if ctx.get("paginator") else len(ctx["users"]),
                   filter_chips=chips, has_filters=bool(chips) or bool(self.request.GET.get("status")),
                   status_links=status_links,
                   unmanageable=services.unmanageable_user_ids(self.request.user, ctx["users"]))  # audit SEC-008
        return ctx


class _UserObjectMixin:
    def get_queryset(self):
        return services.visible_users(self.request.user).select_related("department", "vendor").prefetch_related("groups")


class UserDetailView(PermMixin, _UserObjectMixin, DetailView):
    permission_required = "accounts.view_user"
    template_name = "accounts/user_detail.html"
    context_object_name = "target"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["can_manage"] = services.can_manage_user(self.request.user, self.object)  # audit SEC-008
        if self.request.user.has_perm("audit_logs.view_auditlog"):
            ct = ContentType.objects.get_for_model(User)
            ctx["recent_activity"] = AuditLog.objects.filter(
                content_type=ct, object_id=str(self.object.pk))[:10]
            ctx["history_query"] = f"model={ct.pk}&object_id={self.object.pk}"
        return ctx


def _type_labels(changes):
    """Audit the user type in words ("Vendor user"), not its code ("vendor")."""
    if "user_type" in changes:
        labels = dict(audience_choices())
        changes["user_type"] = [labels.get(v, v) if v else v for v in changes["user_type"]]
    return changes


# Typed passwords never appear in error reports (Django masks these POST fields; audit SEC-006, Dec 2026). The login
# and own-password-change views inherit the same protection from Django's views.
@method_decorator(sensitive_post_parameters("password1", "password2"), name="dispatch")
class UserCreateView(PermMixin, CreateView):
    permission_required = "accounts.add_user"
    form_class = UserCreateForm
    template_name = "accounts/user_form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["actor"] = self.request.user
        return kwargs

    def form_valid(self, form):
        changes = _type_labels(form_changes(form, creating=True))
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request, creating=True)
        messages.success(self.request, f"User “{self.object.username}” was created. The person must choose a new password at "
                                       "the first sign-in.")
        return response

    def get_success_url(self):
        return reverse("accounts:user_detail", args=[self.object.pk])

    def get_context_data(self, **kwargs):
        return super().get_context_data(title="New user", **kwargs)


class UserUpdateView(PermMixin, _UserObjectMixin, UpdateView):
    permission_required = "accounts.change_user"
    form_class = UserUpdateForm
    template_name = "accounts/user_form.html"
    context_object_name = "target"

    def get_object(self, queryset=None):
        target = super().get_object(queryset)
        services.check_can_manage_user(self.request.user, target)  # audit SEC-008
        return target

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["actor"] = self.request.user
        return kwargs

    def form_valid(self, form):
        changes = _type_labels(form_changes(form))
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request)
        messages.success(self.request, f"User “{self.object.username}” was updated.")
        return response

    def get_success_url(self):
        return reverse("accounts:user_detail", args=[self.object.pk])

    def get_context_data(self, **kwargs):
        return super().get_context_data(title=f"Edit {self.object.username}", **kwargs)


@login_required
@permission_required("accounts.change_user", raise_exception=True)
@require_POST
def user_toggle_active(request, pk):
    target = get_object_or_404(services.visible_users(request.user), pk=pk)
    activate = not target.is_active
    try:
        services.set_user_active(actor=request.user, target=target, active=activate)
    except ValidationError as exc:
        messages.error(request, exc.messages[0])
    else:
        log_action(actor=request.user, action=AuditAction.ACTIVATE if activate else AuditAction.DEACTIVATE,
                   obj=target, changes={"is_active": [not activate, activate]}, request=request)
        messages.success(request, f"User “{target.username}” was {'activated' if activate else 'deactivated'}.")
    return redirect("accounts:user_detail", pk=pk)


@sensitive_post_parameters("new_password1", "new_password2")  # audit SEC-006
@login_required
@permission_required("accounts.reset_user_password", raise_exception=True)
def user_password_reset(request, pk):
    target = get_object_or_404(services.visible_users(request.user), pk=pk)
    services.check_can_manage_user(request.user, target)  # audit SEC-008
    form = StyledSetPasswordForm(target, request.POST or None)
    if request.method == "POST" and form.is_valid():
        # saved together with the password; not for the own account: nobody else knows that password (audit SEC-015)
        target.must_change_password = target != request.user
        form.save()
        log_action(actor=request.user, action=AuditAction.PASSWORD_RESET, obj=target, request=request)
        messages.success(request, f"Password for “{target.username}” was reset."
                         + (" The person must choose a new one at the next sign-in." if target.must_change_password else ""))
        return redirect("accounts:user_detail", pk=pk)
    return render(request, "accounts/user_password_reset.html", {"form": form, "target": target})


# ---------------------------------------------------------------- departments
class DepartmentListView(PermMixin, PageSizeMixin, ListView):
    permission_required = "accounts.view_department"
    template_name = "accounts/department_list.html"
    context_object_name = "departments"

    def get_queryset(self):
        qs = Department.objects.select_related("parent").annotate(user_count=Count("users", distinct=True))
        self.filter_form = DepartmentFilterForm(self.request.GET)
        if self.filter_form.is_valid():
            cd = self.filter_form.cleaned_data
            if cd["q"]:
                qs = qs.filter(Q(name__icontains=cd["q"].strip()) | Q(code__icontains=cd["q"].strip()))
            if cd["status"]:
                qs = qs.filter(is_active=cd["status"] == "active")
        return qs.order_by("name")

    def get_context_data(self, **kwargs):
        chips = filter_chips(self.request, self.filter_form, ("q", "status"))
        return super().get_context_data(filter_form=self.filter_form, querystring=_querystring(self.request),
                                        filter_chips=chips, has_filters=bool(chips), **kwargs)


class DepartmentCreateView(PermMixin, CreateView):
    permission_required = "accounts.add_department"
    model = Department
    form_class = DepartmentForm
    template_name = "accounts/department_form.html"
    success_url = reverse_lazy("accounts:department_list")

    def form_valid(self, form):
        changes = form_changes(form, creating=True)
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request, creating=True)
        messages.success(self.request, f"Department “{form.instance.name}” was created.")
        return response

    def get_context_data(self, **kwargs):
        return super().get_context_data(title="New department", **kwargs)


class DepartmentUpdateView(PermMixin, UpdateView):
    permission_required = "accounts.change_department"
    model = Department
    form_class = DepartmentForm
    template_name = "accounts/department_form.html"
    success_url = reverse_lazy("accounts:department_list")

    def form_valid(self, form):
        changes = form_changes(form)
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request)
        messages.success(self.request, f"Department “{form.instance.name}” was updated.")
        return response

    def get_context_data(self, **kwargs):
        return super().get_context_data(title=f"Edit {self.object.name}", **kwargs)


@login_required
@permission_required("accounts.change_department", raise_exception=True)
@require_POST
def department_toggle_active(request, pk):
    dept = get_object_or_404(Department, pk=pk)
    dept.is_active = not dept.is_active
    dept.save(update_fields=["is_active", "updated_at"])
    log_action(actor=request.user, action=AuditAction.ACTIVATE if dept.is_active else AuditAction.DEACTIVATE,
               obj=dept, changes={"is_active": [not dept.is_active, dept.is_active]}, request=request)
    messages.success(request, f"Department “{dept.name}” was {'activated' if dept.is_active else 'deactivated'}.")
    return redirect("accounts:department_list")


# ---------------------------------------------------------------- roles (read-only)
class RoleListView(PermMixin, ListView):
    permission_required = "auth.view_group"
    template_name = "accounts/role_list.html"
    context_object_name = "roles"

    def get_queryset(self):
        return Group.objects.annotate(user_count=Count("user", distinct=True),
                                      permission_count=Count("permissions", distinct=True)).order_by("name")

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        audiences = services.audience_by_role()
        for role in ctx["roles"]:
            role.description = ROLE_DESCRIPTIONS.get(role.name, "")
            role.audience = audiences.get(role.pk)
        return ctx


class _RoleFormView(PermMixin, View):
    """New role / Edit role: a name and permissions chosen from lists grouped by module (Dec 2026)."""
    template_name = "accounts/role_form.html"
    role = None

    def get(self, request, pk=None):
        return self.render(RoleForm(actor=request.user, role=self.role))

    def post(self, request, pk=None):
        form = RoleForm(request.POST, actor=request.user, role=self.role)
        if form.is_valid():
            try:
                role = self.save(form)
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                return redirect("accounts:role_detail", role.pk)
        return self.render(form)

    def render(self, form):
        selected = {str(v) for v in (form["permissions"].value() or [])}
        return render(self.request, self.template_name, {
            "form": form, "groups": form.grouped_permissions(), "selected_count": len(selected),
            "role": self.role, "locked": form.locked, "audience": form.selected_audience()})


class RoleCreateView(_RoleFormView):
    permission_required = ("auth.add_group", "auth.view_group")

    def save(self, form):
        role = services.create_role(actor=self.request.user, name=form.cleaned_data["name"],
                                    permissions=form.cleaned_data["permissions"],
                                    audience=form.cleaned_data["audience"], request=self.request)
        messages.success(self.request, f"Role “{role.name}” was created. Assign it to users from the user form.")
        return role


class _CustomRoleMixin:
    """Edit/delete work on custom roles only; default roles are part of the application."""

    def dispatch(self, request, *args, **kwargs):
        if not self.has_permission():  # sign-in / permission first, then the role
            return self.handle_no_permission()
        self.role = get_object_or_404(Group, pk=kwargs["pk"])
        if not services.is_custom_role(self.role):
            messages.error(request, "Default roles cannot be edited or deleted here.")
            return redirect("accounts:role_detail", self.role.pk)
        return super().dispatch(request, *args, **kwargs)


class RoleUpdateView(_CustomRoleMixin, _RoleFormView):
    permission_required = ("auth.change_group", "auth.view_group")

    def save(self, form):
        role = services.update_role(actor=self.request.user, role=self.role, name=form.cleaned_data["name"],
                                    permissions=form.cleaned_data["permissions"],
                                    audience=form.cleaned_data["audience"], request=self.request)
        messages.success(self.request, f"Role “{role.name}” was saved. Its users have the new permissions right away.")
        return role


class RoleDeleteView(_CustomRoleMixin, PermMixin, View):
    """Delete a custom role. Shows who loses it (other roles, open work) and can move them to another role."""
    permission_required = ("auth.delete_group", "auth.view_group")
    template_name = "accounts/role_confirm_delete.html"

    def get(self, request, pk):
        members = services.role_members(request.user, self.role)
        return self.render(RoleDeleteForm(actor=request.user, role=self.role, members=members), members)

    def post(self, request, pk):
        members = services.role_members(request.user, self.role)
        form = RoleDeleteForm(request.POST, actor=request.user, role=self.role, members=members)
        if form.is_valid():
            name = self.role.name
            replacement = form.cleaned_data.get("replacement")
            try:
                moved, left_without = services.delete_role(actor=request.user, role=self.role,
                                                           replacement=replacement, request=request)
            except ValidationError as exc:
                form.add_error(None, exc)
            else:
                text = f"Role “{name}” was deleted."
                if moved and replacement:
                    text += f" {len(moved)} user{'s' if len(moved) != 1 else ''} now ha{'ve' if len(moved) != 1 else 's'} the role “{replacement.name}” instead."
                elif moved:
                    text += f" {len(moved)} user{'s' if len(moved) != 1 else ''} lost this role."
                messages.success(request, text)
                if left_without:
                    messages.warning(request, "Without any role now (they can sign in but do almost nothing): "
                                     + ", ".join(u.username for u in left_without) + ". Give them a role on the user form.")
                return redirect("accounts:role_list")
        return self.render(form, members)

    def render(self, form, members):
        visible = set(services.visible_users(self.request.user).filter(groups=self.role).values_list("pk", flat=True))
        return render(self.request, self.template_name, {
            "role": self.role, "form": form, "members": members, "visible_ids": visible,
            "without_role": sum(1 for m in members if not m.other_roles),
            "open_work": sum(m.open_tickets + m.open_incidents for m in members)})


class RoleDetailView(PermMixin, DetailView):
    permission_required = "auth.view_group"
    model = Group
    template_name = "accounts/role_detail.html"
    context_object_name = "role"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        grouped = OrderedDict()
        perms = self.object.permissions.select_related("content_type").order_by("content_type__app_label", "codename")
        for perm in perms:
            perm.label = permission_label(perm)
            grouped.setdefault(perm.content_type.app_label, []).append(perm)
        members = services.visible_users(self.request.user).filter(groups=self.object).order_by("username")
        ctx.update(grouped_permissions=grouped, members=members, is_custom=services.is_custom_role(self.object),
                   audience=services.role_audience(self.object),
                   description=ROLE_DESCRIPTIONS.get(self.object.name, ""))
        return ctx
