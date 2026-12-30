from collections import Counter

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Case, IntegerField, Q, Value, When
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST
from django.views.generic import DetailView, ListView

from apps.common.views import filter_chips, PermMixin, SortMixin, querystring_without_page
from apps.tickets import services as ticket_services
from apps.tickets.models import Ticket

from . import services
from .forms import (AssignForm, DocumentationForm, IncidentCreateForm, IncidentEditForm, IncidentFilterForm,
                    LinkTicketForm, StatusForm, UpdateForm)
from .models import Incident

PAGE_SIZE = 20
SEVERITY_RANK = Case(When(severity="sev1", then=Value(0)), When(severity="sev2", then=Value(1)),
                     When(severity="sev3", then=Value(2)), default=Value(3), output_field=IntegerField())
SORTS = {"created": ("created_at", "id"), "number": ("number",), "severity": ("severity_rank", "-created_at"),
         "status": ("status", "-created_at"), "started": ("started_at", "id")}


def _flash(request, exc_or_form):
    if isinstance(exc_or_form, ValidationError):
        for message in exc_or_form.messages:
            messages.error(request, message)
        return
    for field, errors in exc_or_form.errors.items():
        label = "" if field == "__all__" else f"{exc_or_form.fields[field].label or field}: "
        for error in errors:
            messages.error(request, f"{label}{error}")


def _get_incident(request, pk):
    return get_object_or_404(services.visible_incidents(request.user), pk=pk)


def _need(request, perm):
    if not request.user.has_perm(perm):
        raise PermissionDenied


# ------------------------------------------------------------------ list
class IncidentListView(PermMixin, SortMixin, ListView):
    permission_required = "incidents.view_incident"
    sorts = SORTS
    default_sort = "-created"
    template_name = "incidents/incident_list.html"
    paginate_by = PAGE_SIZE
    context_object_name = "incidents"
    PAGE_SIZES = (10, 20, 50, 100)

    def get_paginate_by(self, queryset):
        try:
            size = int(self.request.GET.get("per_page", PAGE_SIZE))
        except (TypeError, ValueError):
            size = PAGE_SIZE
        self.per_page = size if size in self.PAGE_SIZES else PAGE_SIZE
        return self.per_page
    SCOPES = {"mine": "Mine", "unassigned": "Unassigned", "active": "Active"}

    def get_queryset(self):
        user = self.request.user
        qs = services.visible_incidents(user).annotate(severity_rank=SEVERITY_RANK)
        scope = self.request.GET.get("scope", "")
        self.scope = scope if scope in self.SCOPES else ""
        if self.scope == "mine":
            qs = qs.filter(Q(owner=user) | Q(reported_by=user))
        elif self.scope == "unassigned":
            qs = qs.filter(owner__isnull=True, status__in=services.ACTIVE_STATUSES)
        elif self.scope == "active":
            qs = qs.filter(status__in=services.ACTIVE_STATUSES)
        self.filter_form = IncidentFilterForm(self.request.GET, user=user)
        if self.filter_form.is_valid():
            cd = self.filter_form.cleaned_data
            if cd["q"]:
                q = cd["q"].strip()
                qs = qs.filter(Q(number__icontains=q) | Q(title__icontains=q) | Q(affected_service__icontains=q))
            if cd["status"] == "active":
                qs = qs.filter(status__in=services.ACTIVE_STATUSES)
            elif cd["status"]:
                qs = qs.filter(status=cd["status"])
            if cd["severity"]:
                qs = qs.filter(severity=cd["severity"])
            if cd["owner"] == "me":
                qs = qs.filter(owner=user)
            elif cd["owner"] == "none":
                qs = qs.filter(owner__isnull=True)
            elif cd["owner"]:
                qs = qs.filter(owner_id=cd["owner"])
            if cd.get("vendor"):
                qs = qs.filter(vendor=cd["vendor"])
        return self.apply_sort(qs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        params = self.request.GET.copy()
        params.pop("page", None)
        sort_urls = self.sort_urls()
        scope_links = []
        for key, label in [("", "All")] + list(self.SCOPES.items()):
            p = self.request.GET.copy()
            p.pop("page", None)
            if key:
                p["scope"] = key
            else:
                p.pop("scope", None)
            scope_links.append((key, label, "?" + p.urlencode() if p else "?"))
        active = Counter(services.visible_incidents(self.request.user).filter(status__in=services.ACTIVE_STATUSES).values_list("severity", flat=True))
        ctx.update(filter_form=self.filter_form, sort=self.sort, sort_urls=sort_urls, scope=self.scope, scope_links=scope_links,
                   querystring=querystring_without_page(self.request),
                   active_counts=[(sev.label, active.get(sev.value, 0), sev.value) for sev in Incident.Severity],
                   filter_chips=filter_chips(self.request, self.filter_form, ("q", "status", "severity", "owner", "vendor")),
                   page_sizes=self.PAGE_SIZES, per_page=getattr(self, "per_page", PAGE_SIZE))
        ctx["has_filters"] = bool(ctx["filter_chips"]) or bool(self.scope)
        return ctx


# ------------------------------------------------------------------ declare / edit / documentation
@login_required
def incident_create(request):
    _need(request, "incidents.add_incident")
    initial = {}
    source = request.GET.get("ticket", "")
    if request.method == "GET" and source.isdigit():
        ticket = ticket_services.visible_tickets(request.user).filter(pk=int(source)).first()
        if ticket:
            initial = {"title": ticket.title, "description": ticket.description, "affected_service": ticket.category.name,
                       "tickets_text": ticket.number}
    form = IncidentCreateForm(request.POST if request.method == "POST" else None, user=request.user, initial=initial)
    if request.method == "POST" and form.is_valid():
        cd = form.cleaned_data
        try:
            incident = services.declare_incident(
                actor=request.user, title=cd["title"], description=cd["description"], severity=cd["severity"],
                affected_service=cd["affected_service"], impact=cd["impact"], started_at=cd["started_at"],
                vendor=cd.get("vendor"), owner=cd.get("owner"), tickets=form.tickets, request=request)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, f"Incident {incident.number} was declared.")
            return redirect("incidents:incident_detail", pk=incident.pk)
    return render(request, "incidents/form.html", {"form": form, "title": "Declare incident", "back_url": reverse("incidents:incident_list"),
                                                    "guide": True, "mode": "create"})


@login_required
def incident_edit(request, pk):
    _need(request, "incidents.change_incident")
    incident = _get_incident(request, pk)
    back = reverse("incidents:incident_detail", args=[pk])
    if incident.is_closed:
        messages.error(request, "A closed incident cannot be edited. Reopen it first.")
        return redirect(back)
    form = IncidentEditForm(request.POST if request.method == "POST" else None, instance=incident)
    if request.method == "POST" and form.is_valid():
        cd, fresh = form.cleaned_data, Incident.objects.get(pk=incident.pk)
        try:
            changes = services.update_details(incident=fresh, actor=request.user, title=cd["title"], description=cd["description"],
                                              severity=cd["severity"], affected_service=cd["affected_service"], impact=cd["impact"],
                                              started_at=cd["started_at"], request=request)
        except ValidationError as exc:
            form.add_error(None, exc)
        else:
            messages.success(request, "Incident updated." if changes else "No changes were made.")
            return redirect(back)
    return render(request, "incidents/form.html", {"form": form, "title": f"Edit {incident.number}", "back_url": back, "guide": True,
                                                    "mode": "edit", "incident": incident})


@login_required
def incident_document(request, pk):
    _need(request, "incidents.resolve_incident")
    incident = _get_incident(request, pk)
    back = reverse("incidents:incident_detail", args=[pk])
    form = DocumentationForm(request.POST if request.method == "POST" else None, incident=incident)
    if request.method == "POST" and form.is_valid():
        changes = services.update_documentation(incident=incident, actor=request.user, request=request, **form.cleaned_data)
        messages.success(request, "Resolution documentation saved." if changes else "No changes were made.")
        return redirect(back)
    return render(request, "incidents/form.html", {"form": form, "title": f"Resolution documentation - {incident.number}", "back_url": back,
                                                    "mode": "document", "incident": incident})


# ------------------------------------------------------------------ detail + actions
class IncidentDetailView(PermMixin, DetailView):
    permission_required = "incidents.view_incident"
    template_name = "incidents/incident_detail.html"
    context_object_name = "incident"

    def get_queryset(self):
        return services.visible_incidents(self.request.user)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user, incident = self.request.user, self.object
        ctx["updates"] = list(incident.updates.select_related("author__vendor"))
        ctx["update_counts"] = {"updates": sum(1 for u in ctx["updates"] if u.kind == "comment"),
                                "changes": sum(1 for u in ctx["updates"] if u.kind != "comment")}
        links = list(incident.ticket_links.select_related("ticket", "linked_by"))
        visible = set(ticket_services.visible_tickets(user).filter(pk__in=[l.ticket_id for l in links]).values_list("pk", flat=True))
        ctx["links"] = [(link, link.ticket_id in visible) for link in links]
        status_form = StatusForm(user=user, incident=incident)
        ctx["status_form"] = status_form if status_form.fields["status"].choices else None
        open_ = not incident.is_closed
        if open_ and user.has_perm("incidents.assign_incident"):
            ctx["assign_form"] = AssignForm(actor=user, incident=incident)
        if open_ and user.has_perm("incidents.add_incidentupdate"):
            ctx["update_form"] = UpdateForm()
        if open_ and user.has_perm("incidents.link_ticket"):
            ctx["link_form"] = LinkTicketForm()
        ctx["can_take"] = open_ and user.has_perm("incidents.change_incident") and incident.owner_id is None
        ctx["can_edit"] = open_ and user.has_perm("incidents.change_incident")
        ctx["can_document"] = user.has_perm("incidents.resolve_incident")
        ctx["has_documentation"] = bool(incident.resolution_notes or incident.root_cause or incident.preventive_actions)
        return ctx


@login_required
@require_POST
def incident_assign(request, pk):
    _need(request, "incidents.assign_incident")
    incident = _get_incident(request, pk)
    form = AssignForm(request.POST, actor=request.user, incident=incident)
    if form.is_valid():
        try:
            changes = services.assign_incident(incident=incident, actor=request.user, owner=form.cleaned_data["owner"],
                                               vendor=form.cleaned_data["vendor"], request=request)
            messages.success(request, "Assignment updated." if changes else "No changes were made.")
        except ValidationError as exc:
            _flash(request, exc)
    else:
        _flash(request, form)
    return redirect("incidents:incident_detail", pk=pk)


@login_required
@require_POST
def incident_take(request, pk):
    _need(request, "incidents.change_incident")
    incident = _get_incident(request, pk)
    if incident.owner_id:
        messages.error(request, "This incident already has an owner.")
    else:
        try:
            services.take_incident(incident=incident, actor=request.user, request=request)
            messages.success(request, f"You now own {incident.number}.")
        except ValidationError as exc:
            _flash(request, exc)
    return redirect("incidents:incident_detail", pk=pk)


@login_required
@require_POST
def incident_status(request, pk):
    _need(request, "incidents.view_incident")
    incident = _get_incident(request, pk)
    form = StatusForm(request.POST, user=request.user, incident=incident)
    if not form.fields["status"].choices:
        raise PermissionDenied
    if form.is_valid():
        cd = form.cleaned_data
        try:
            services.change_status(incident=incident, actor=request.user, new_status=cd["status"], resolution_notes=cd["resolution_notes"],
                                   root_cause=cd["root_cause"], preventive_actions=cd["preventive_actions"], reason=cd["reason"], request=request)
            messages.success(request, f"Status changed to {incident.get_status_display().lower()}.")
        except ValidationError as exc:
            _flash(request, exc)
    else:
        _flash(request, form)
    return redirect("incidents:incident_detail", pk=pk)


@login_required
@require_POST
def incident_update_add(request, pk):
    _need(request, "incidents.add_incidentupdate")
    incident = _get_incident(request, pk)
    form = UpdateForm(request.POST)
    if form.is_valid():
        try:
            services.add_update(incident=incident, author=request.user, message=form.cleaned_data["message"], request=request)
            messages.success(request, "Update posted.")
        except ValidationError as exc:
            _flash(request, exc)
            if not services.can_view(request.user, incident):  # moved to another vendor meanwhile: the page would be a 404
                return redirect("incidents:incident_list")
    else:
        _flash(request, form)
    return redirect("incidents:incident_detail", pk=pk)


@login_required
@require_POST
def incident_link(request, pk):
    _need(request, "incidents.link_ticket")
    incident = _get_incident(request, pk)
    form = LinkTicketForm(request.POST)
    if form.is_valid():
        try:
            ticket = services.find_ticket(request.user, form.cleaned_data["ticket_number"])
            services.link_ticket(incident=incident, ticket=ticket, actor=request.user, request=request)
            messages.success(request, f"{ticket.number} linked.")
        except ValidationError as exc:
            _flash(request, exc)
    else:
        _flash(request, form)
    return redirect("incidents:incident_detail", pk=pk)


@login_required
@require_POST
def incident_unlink(request, pk, ticket_pk):
    _need(request, "incidents.link_ticket")
    incident = _get_incident(request, pk)
    ticket = get_object_or_404(Ticket, pk=ticket_pk)
    try:
        services.unlink_ticket(incident=incident, ticket=ticket, actor=request.user, request=request)
        messages.success(request, f"{ticket.number} unlinked.")
    except ValidationError as exc:
        _flash(request, exc)
    return redirect("incidents:incident_detail", pk=pk)


@login_required
@require_POST
def ticket_link_incident(request, ticket_pk):
    """Link a ticket to an incident from the ticket page."""
    _need(request, "incidents.link_ticket")
    ticket = get_object_or_404(ticket_services.visible_tickets(request.user), pk=ticket_pk)
    incident_id = request.POST.get("incident", "")
    incident = services.visible_incidents(request.user).filter(pk=incident_id).first() if incident_id.isdigit() else None
    if incident is None:
        messages.error(request, "Choose an incident to link.")
    else:
        try:
            services.link_ticket(incident=incident, ticket=ticket, actor=request.user, request=request)
            messages.success(request, f"{ticket.number} linked to {incident.number}.")
        except ValidationError as exc:
            _flash(request, exc)
    return redirect("tickets:ticket_detail", pk=ticket_pk)
