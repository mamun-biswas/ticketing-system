
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET, require_POST
from django.views.generic import DetailView, ListView

from apps.common import file_views
from apps.common.views import PermMixin, SortMixin, querystring_without_page

from . import services
from .forms import (ApproveForm, RejectForm, AssignForm, CommentForm, StatusForm, TicketCreateForm, TicketEditForm,
                    TicketFilterForm)
from .models import Ticket
from .views_attachments import attachment_download, attachment_preview
from .views_categories import CategoryCreateView, CategoryListView, CategoryUpdateView, category_toggle_active

# Attachment and category views live in views_attachments.py / views_categories.py (technical audit ARCH-004, Dec
# 2026) and are re-exported here.
REEXPORTED = (file_views, attachment_download, attachment_preview, CategoryCreateView, CategoryListView, CategoryUpdateView,
              category_toggle_active)
PAGE_SIZE = 20
PAGE_SIZES = (10, 20, 50, 100)
TICKET_SORTS = {
    "created": ("created_at", "id"), "number": ("number",), "title": ("title",), "status": ("status", "-created_at"),
    "priority": ("priority_rank", "-created_at"), "updated": ("updated_at", "id"),
}
PRIORITY_RANK = Case(When(priority="critical", then=Value(0)), When(priority="high", then=Value(1)),
                     When(priority="medium", then=Value(2)), default=Value(3), output_field=IntegerField())


def _flash_errors(request, form_or_exc):
    if isinstance(form_or_exc, ValidationError):
        for message in form_or_exc.messages:
            messages.error(request, message)
        return
    for field, errors in form_or_exc.errors.items():
        label = "" if field == "__all__" else f"{form_or_exc.fields[field].label or field}: "
        for error in errors:
            messages.error(request, f"{label}{error}")


def _get_ticket(request, pk):
    return get_object_or_404(services.visible_tickets(request.user), pk=pk)


# ------------------------------------------------------------------ list
class TicketListView(PermMixin, SortMixin, ListView):
    permission_required = "tickets.view_ticket"
    sorts = TICKET_SORTS
    default_sort = "-created"
    template_name = "tickets/ticket_list.html"
    paginate_by = PAGE_SIZE
    context_object_name = "tickets"

    SCOPES = {"mine": "My tickets", "assigned": "Assigned to me", "unassigned": "Unassigned", "open": "Not resolved/closed"}
    APPROVAL_SCOPE = {"approval": "Awaiting approval"}

    def available_scopes(self):
        user = self.request.user
        if user.vendor_id:  # vendor users: tickets they raised, tickets assigned to them, their vendor's open work
            return {k: self.SCOPES[k] for k in ("mine", "assigned", "open")}
        return {**self.SCOPES, **self.APPROVAL_SCOPE} if services.can_approve(user) else self.SCOPES

    def get(self, request, *args, **kwargs):
        # Command palette "Open ticket TKT-…" (UI/UX audit M6): an exact number the user can see opens the ticket;
        # anything else falls through to the normal search.
        if "go" in request.GET:
            q = request.GET.get("q", "").strip()
            hit = q and services.visible_tickets(request.user).filter(number__iexact=q).values_list("pk", flat=True).first()
            if hit:
                return redirect("tickets:ticket_detail", pk=hit)
            params = request.GET.copy()
            params.pop("go")
            return redirect(request.path + ("?" + params.urlencode() if params else ""))
        return super().get(request, *args, **kwargs)

    def get_paginate_by(self, queryset):
        try:
            size = int(self.request.GET.get("per_page", PAGE_SIZE))
        except (TypeError, ValueError):
            size = PAGE_SIZE
        self.per_page = size if size in PAGE_SIZES else PAGE_SIZE
        return self.per_page

    def get_queryset(self):
        user = self.request.user
        qs = services.visible_tickets(user).select_related("requester__department").annotate(priority_rank=PRIORITY_RANK)
        scope = self.request.GET.get("scope", "")
        self.scope = scope if scope in self.available_scopes() else ""
        if self.scope == "mine":
            qs = qs.filter(Q(requester=user) | Q(created_by=user))
        elif self.scope == "assigned":
            qs = qs.filter(assignee=user)
        elif self.scope == "unassigned":
            qs = qs.filter(assignee__isnull=True, status__in=services.ACTIVE_STATUSES)
        elif self.scope == "open":
            qs = qs.filter(status__in=services.ACTIVE_STATUSES)
        elif self.scope == "approval":
            qs = qs.filter(status=Ticket.Status.APPROVAL)
        self.filter_form = TicketFilterForm(self.request.GET, user=user)
        if self.filter_form.is_valid():
            cd = self.filter_form.cleaned_data
            if cd["q"]:
                q = cd["q"].strip()
                qs = qs.filter(Q(number__icontains=q) | Q(title__icontains=q) | Q(description__icontains=q)
                               | Q(requester__username__icontains=q) | Q(requester__first_name__icontains=q)
                               | Q(requester__last_name__icontains=q))
            if cd["status"] == "active":
                qs = qs.filter(status__in=services.ACTIVE_STATUSES)
            elif cd["status"]:
                qs = qs.filter(status=cd["status"])
            if cd["priority"]:
                qs = qs.filter(priority=cd["priority"])
            if cd["category"]:
                qs = qs.filter(category=cd["category"])
            if cd.get("subcategory"):
                qs = qs.filter(subcategory=cd["subcategory"])
            if cd["assignee"] == "me":
                qs = qs.filter(assignee=user)
            elif cd["assignee"] == "none":
                qs = qs.filter(assignee__isnull=True)
            elif cd["assignee"]:
                qs = qs.filter(assignee_id=cd["assignee"])
            if cd.get("vendor"):
                qs = qs.filter(vendor=cd["vendor"])
            if cd.get("department"):
                qs = qs.filter(requester__department=cd["department"])
            if cd.get("created_from"):
                qs = qs.filter(created_at__gte=timezone.make_aware(timezone.datetime.combine(cd["created_from"], timezone.datetime.min.time())))
            if cd.get("created_to"):
                end = cd["created_to"] + timezone.timedelta(days=1)
                qs = qs.filter(created_at__lt=timezone.make_aware(timezone.datetime.combine(end, timezone.datetime.min.time())))
        return self.apply_sort(qs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        params = self.request.GET.copy()
        params.pop("page", None)
        sort_urls = self.sort_urls()
        scope_links = []
        for key, label in [("", "All")] + list(self.available_scopes().items()):
            p = self.request.GET.copy()
            p.pop("page", None)
            if key:
                p["scope"] = key
            else:
                p.pop("scope", None)
            scope_links.append((key, label, "?" + p.urlencode() if p else "?"))
        ctx.update(filter_form=self.filter_form, sort=self.sort, sort_urls=sort_urls, scope=self.scope,
                   scope_links=scope_links, querystring=querystring_without_page(self.request),
                   filter_chips=self.filter_chips(), page_sizes=PAGE_SIZES, per_page=getattr(self, "per_page", PAGE_SIZE),
                   has_filters=bool(self.filter_chips()) or bool(self.scope))
        data = self.filter_form.cleaned_data if self.filter_form.is_valid() else {}
        extra = sum(1 for k in ("category", "subcategory", "vendor", "department") if data.get(k)) + \
            (1 if data.get("created_from") or data.get("created_to") else 0)
        ctx.update(extra_filter_count=extra, extra_open=bool(extra) or any(self.filter_form.errors.get(k) for k in
                   ("category", "subcategory", "vendor", "department", "created_from", "created_to")))
        bulk = services.bulk_actions(self.request.user)
        if bulk:
            ctx.update(bulk=bulk, bulk_limit=services.BULK_LIMIT, bulk_next=self.request.get_full_path(),
                       bulk_priorities=Ticket.Priority.choices,
                       bulk_assignees=AssignForm.grouped_choices(self.request.user) if "assign" in bulk["actions"] else [])
        return ctx

    CHIP_FIELDS = ("q", "status", "priority", "category", "subcategory", "assignee", "vendor", "department", "created_from", "created_to")

    def filter_chips(self):
        """Active filters as (label, value, url-without-this-filter) for the removable chips above the table."""
        if hasattr(self, "_chips"):
            return self._chips
        form, chips = self.filter_form, []
        data = form.cleaned_data if form.is_valid() else {}
        for name in self.CHIP_FIELDS:
            if name not in form.fields or not data.get(name):
                continue
            field, value = form.fields[name], data[name]
            if hasattr(field, "choices") and not hasattr(value, "pk"):
                shown = dict((str(k), v) for k, v in field.choices).get(str(value), value)
            elif hasattr(value, "strftime"):
                shown = value.strftime("%d %b %Y")
            else:
                shown = str(value)
            params = self.request.GET.copy()
            params.pop(name, None)
            params.pop("page", None)
            chips.append((field.label or name.title(), shown, "?" + params.urlencode()))
        self._chips = chips
        return chips


# ------------------------------------------------------------------ create / edit
@login_required
def ticket_create(request):
    if not request.user.has_perm("tickets.add_ticket"):
        raise PermissionDenied
    form = TicketCreateForm(request.POST or None, request.FILES or None, user=request.user)
    if request.method == "POST" and form.is_valid():
        cd = form.cleaned_data
        try:
            with transaction.atomic():
                category, subcategory, created = services.ensure_categories(
                    actor=request.user, category=cd.get("category"), subcategory=cd.get("subcategory"),
                    new_category=cd.get("new_category", ""), new_subcategory=cd.get("new_subcategory", ""), request=request)
                ticket = services.create_ticket(
                    actor=request.user, requester=form.get_requester(), title=cd["title"], description=cd["description"],
                    category=category, subcategory=subcategory, priority=form.get_priority(),
                    uploads=form.uploads, request=request)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            for label in created:
                messages.info(request, f"New category “{label}” was added.")
            if ticket.awaiting_approval:
                messages.success(request, f"Ticket {ticket.number} was sent to {settings.ORG_NAME} for approval. "
                                          "You will be notified when it is approved.")
            else:
                messages.success(request, f"Ticket {ticket.number} was created.")
            return redirect("tickets:ticket_detail", pk=ticket.pk)
    return render(request, "tickets/ticket_form.html", {"form": form, "title": "New ticket", **_attach_limits(),
                                                        "back_url": reverse("tickets:ticket_list")})


@login_required
def ticket_edit(request, pk):
    if not request.user.has_perm("tickets.change_ticket"):
        raise PermissionDenied
    ticket = _get_ticket(request, pk)
    back = reverse("tickets:ticket_detail", args=[ticket.pk])
    if ticket.is_closed:
        messages.error(request, "A closed ticket cannot be edited. Reopen it first.")
        return redirect(back)
    form = TicketEditForm(request.POST or None, instance=ticket, user=request.user)
    if request.method == "POST" and form.is_valid():
        cd = form.cleaned_data
        fresh = Ticket.objects.get(pk=ticket.pk)  # the ModelForm already modified `ticket` in memory
        try:
            with transaction.atomic():
                category, subcategory, created = services.ensure_categories(
                    actor=request.user, category=cd.get("category"), subcategory=cd.get("subcategory"),
                    new_category=cd.get("new_category", ""), new_subcategory=cd.get("new_subcategory", ""), request=request)
                changes = services.update_ticket_details(
                    ticket=fresh, actor=request.user, title=cd["title"], description=cd["description"],
                    category=category, subcategory=subcategory, priority=cd["priority"], request=request)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            for label in created:
                messages.info(request, f"New category “{label}” was added.")
            messages.success(request, "Ticket updated." if changes else "No changes were made.")
            return redirect(back)
    return render(request, "tickets/ticket_form.html", {"form": form, "title": f"Edit {ticket.number}", "back_url": back,
                                                        "ticket": ticket})


# ------------------------------------------------------------------ detail + actions
class TicketDetailView(PermMixin, DetailView):
    permission_required = "tickets.view_ticket"
    template_name = "tickets/ticket_detail.html"
    context_object_name = "ticket"

    def get_queryset(self):
        return services.visible_tickets(self.request.user)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user, ticket = self.request.user, self.object
        ctx["comments"] = services.visible_comments(user, ticket)
        ctx["attachments"] = services.visible_attachments(user).filter(ticket=ticket, comment__isnull=True)
        ctx.update(_attach_limits())
        ctx["history"] = services.visible_history(user, ticket)
        status_form = StatusForm(user=user, ticket=ticket)
        ctx["status_form"] = status_form if status_form.fields["status"].choices else None
        waiting = ticket.awaiting_approval
        if user.has_perm("tickets.assign_ticket") and not ticket.is_closed and not waiting:
            ctx["assign_form"] = AssignForm(actor=user, ticket=ticket)
        ctx["can_take"] = (user.has_perm("tickets.change_ticket") and not ticket.is_closed and not waiting
                           and ticket.assignee_id is None)
        if services.can_approve(user, ticket):
            ctx["approve_form"] = ApproveForm(ticket=ticket)
            ctx["reject_form"] = RejectForm()
        ctx["can_edit"] = user.has_perm("tickets.change_ticket") and not ticket.is_closed
        if user.has_perm("tickets.add_ticketcomment") and not ticket.is_closed:
            ctx["comment_form"] = CommentForm(user=user)
        # One chronological activity stream: public comments, internal notes and recorded changes.
        activity = [{"kind": "note" if c.is_internal else "comment", "at": c.created_at, "item": c} for c in ctx["comments"]]
        activity += [{"kind": "event", "at": h.created_at, "item": h} for h in ctx["history"]]
        activity.sort(key=lambda a: (a["at"], 0 if a["kind"] == "event" else 1))
        ctx["activity"] = activity
        ctx["ticket_list"] = [ticket]
        ctx["activity_counts"] = {"comments": sum(1 for a in activity if a["kind"] != "event"),
                                  "events": sum(1 for a in activity if a["kind"] == "event")}
        return ctx


@login_required
@require_POST
def ticket_assign(request, pk):
    if not request.user.has_perm("tickets.assign_ticket"):
        raise PermissionDenied
    ticket = _get_ticket(request, pk)
    form = AssignForm(request.POST, actor=request.user, ticket=ticket)
    if form.is_valid():
        try:
            changes = services.assign_ticket(ticket=ticket, actor=request.user, assignee=form.cleaned_data["assignee"],
                                             vendor=form.cleaned_data["vendor"], request=request)
            messages.success(request, "Assignment updated." if changes else "No changes were made.")
        except ValidationError as exc:
            _flash_errors(request, exc)
    else:
        _flash_errors(request, form)
    return redirect("tickets:ticket_detail", pk=pk)


@login_required
@require_POST
def ticket_bulk(request):
    """Bulk assign / priority / status from the ticket list (UI/UX audit M7). Only tickets the user can see are
    touched; each one goes through the normal service and is reported as updated, unchanged or skipped."""
    if not services.bulk_actions(request.user):
        raise PermissionDenied
    nxt = request.POST.get("next", "")
    back = nxt if url_has_allowed_host_and_scheme(nxt, allowed_hosts={request.get_host()}, require_https=request.is_secure()) \
        else reverse("tickets:ticket_list")
    ids = list(dict.fromkeys(i for i in request.POST.getlist("ids") if i.isdigit()))
    if not ids:
        messages.error(request, "Select at least one ticket.")
        return redirect(back)
    if len(ids) > services.BULK_LIMIT:
        messages.error(request, f"Select at most {services.BULK_LIMIT} tickets at a time.")
        return redirect(back)
    tickets = list(services.visible_tickets(request.user).filter(pk__in=ids).order_by("number"))
    action = request.POST.get("action", "")
    value = request.POST.get({"assign": "assignee", "priority": "priority", "status": "status"}.get(action, "value"), "")
    try:
        updated, unchanged, skipped = services.bulk_update(actor=request.user, tickets=tickets, action=action, value=value,
                                                          note=request.POST.get("note", ""), request=request)
    except ValidationError as exc:
        _flash_errors(request, exc)
        return redirect(back)
    missing = len(ids) - len(tickets)
    parts = [f"{updated} updated"]
    if unchanged:
        parts.append(f"{unchanged} already set")
    if skipped or missing:
        parts.append(f"{len(skipped) + missing} skipped")
    (messages.success if updated or not (skipped or missing) else messages.warning)(request, ", ".join(parts) + ".")
    for number, reason in skipped[:10]:
        messages.warning(request, f"{number}: {reason}")
    if len(skipped) > 10:
        messages.warning(request, f"…and {len(skipped) - 10} more skipped.")
    if missing:
        messages.warning(request, f"{missing} selected ticket(s) could not be found or are not visible to you.")
    return redirect(back)


@login_required
@require_POST
def ticket_approve(request, pk):
    ticket = _get_ticket(request, pk)
    if not services.can_approve(request.user):
        raise PermissionDenied
    form = ApproveForm(request.POST, ticket=ticket)
    if form.is_valid():
        try:
            services.approve_ticket(ticket=ticket, actor=request.user, priority=form.cleaned_data["priority"],
                                    request=request)
            messages.success(request, f"{ticket.number} was approved. It is now a new ticket waiting for assignment.")
        except ValidationError as exc:
            _flash_errors(request, exc)
    else:
        _flash_errors(request, form)
    return redirect("tickets:ticket_detail", pk=pk)


@login_required
@require_POST
def ticket_reject(request, pk):
    ticket = _get_ticket(request, pk)
    if not services.can_approve(request.user):
        raise PermissionDenied
    form = RejectForm(request.POST)
    if form.is_valid():
        try:
            services.reject_ticket(ticket=ticket, actor=request.user, reason=form.cleaned_data["reason"],
                                   request=request)
            messages.success(request, f"{ticket.number} was not approved. The vendor has been told why.")
        except ValidationError as exc:
            _flash_errors(request, exc)
    else:
        _flash_errors(request, form)
    return redirect("tickets:ticket_detail", pk=pk)


@login_required
@require_POST
def ticket_take(request, pk):
    """Self-assignment of an unassigned ticket by someone who can work tickets."""
    if not request.user.has_perm("tickets.change_ticket"):
        raise PermissionDenied
    ticket = _get_ticket(request, pk)
    if ticket.assignee_id:
        messages.error(request, "This ticket is already assigned.")
    else:
        try:
            services.assign_ticket(ticket=ticket, actor=request.user, assignee=request.user, vendor=ticket.vendor,
                                   request=request, check_assignable=False)
            messages.success(request, f"{ticket.number} is now assigned to you.")
        except ValidationError as exc:
            _flash_errors(request, exc)
    return redirect("tickets:ticket_detail", pk=pk)


@login_required
@require_POST
def ticket_status(request, pk):
    ticket = _get_ticket(request, pk)
    form = StatusForm(request.POST, user=request.user, ticket=ticket)
    if not form.fields["status"].choices:
        raise PermissionDenied
    if form.is_valid():
        try:
            services.change_status(ticket=ticket, actor=request.user, new_status=form.cleaned_data["status"],
                                   resolution=form.cleaned_data["resolution"], reason=form.cleaned_data["reason"],
                                   request=request)
            messages.success(request, f"Status changed to {ticket.get_status_display().lower()}.")
        except ValidationError as exc:
            _flash_errors(request, exc)
    else:
        _flash_errors(request, form)
    return redirect("tickets:ticket_detail", pk=pk)


@login_required
@require_POST
def ticket_comment(request, pk):
    if not request.user.has_perm("tickets.add_ticketcomment"):
        raise PermissionDenied
    ticket = _get_ticket(request, pk)
    form = CommentForm(request.POST, request.FILES, user=request.user)
    if form.is_valid():
        try:
            services.add_comment(ticket=ticket, author=request.user, body=form.cleaned_data["body"],
                                 is_internal=bool(form.cleaned_data.get("is_internal")),
                                 uploads=form.uploads, request=request)
            messages.success(request, "Comment added.")
        except ValidationError as exc:
            _flash_errors(request, exc)
    else:
        _flash_errors(request, form)
    return redirect("tickets:ticket_detail", pk=pk)


def _attach_limits():
    return {"attach_max_mb": settings.TICKET_ATTACHMENT_MAX_BYTES // (1024 * 1024),
            "attach_max_files": settings.TICKET_ATTACHMENT_MAX_FILES}


@login_required
@require_GET
def requester_search(request):
    """People matching `q` for the New ticket requester list (search mode, audit QUERY-004). Same permission and the
    same people as the form; never for vendor users (they never see the organisation's people)."""
    user = request.user
    from .forms import can_choose_requester, search_requesters, user_label
    if not can_choose_requester(user):
        raise PermissionDenied
    people, more = search_requesters(user, request.GET.get("q", "").strip()[:100])
    response = JsonResponse({"results": [{"id": u.pk, "text": user_label(u)} for u in people], "more": more})
    response["Cache-Control"] = "private, no-store"
    return response
