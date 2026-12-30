from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
from django.views.generic import CreateView, DetailView, ListView, UpdateView

from apps.audit_logs.models import AuditAction
from apps.audit_logs.services import form_changes, log_action, log_changes
from apps.common.views import PermMixin
from apps.operations.models import JobRun
from apps.operations.services import record_job

from . import services
from .forms import CalendarForm, HolidayForm, PolicyForm, RuleForm
from .models import EscalationRule, SLACalendar, SLAHoliday, SLAPolicy


# ------------------------------------------------------------------ overview + manual check
class OverviewView(PermMixin, ListView):
    permission_required = "sla.view_slapolicy"
    template_name = "sla/overview.html"
    context_object_name = "attention"

    def get_queryset(self):
        self.data = services.running_figures(self.request.user)
        return self.data["attention"]

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        days = self.request.GET.get("days", "30")
        days = int(days) if days in ("7", "30", "90") else 30
        ctx.update(counts=self.data["counts"], total=self.data["total"], attention_total=self.data["attention_total"],
                   days=days, day_options=(7, 30, 90), compliance=services.compliance(self.request.user, days),
                   can_run=self.request.user.has_perm("sla.run_sla_check"),
                   states=services.STATE_LABELS, computed_at=self.data.get("computed_at") if settings.SLA_FIGURES_CACHE_SECONDS else None,
                   kpis=[(key, services.STATE_LABELS[key], self.data["counts"].get(key, 0))
                         for key in ("breached", "at_risk", "running", "paused")])
        return ctx


@transaction.non_atomic_requests
@login_required
@require_POST
def run_check(request):
    """Like the scheduled check: every ticket is saved by itself. One transaction around the whole run made everybody's
    saves wait until it had finished (SQLite, 10 s with many alerts due; audit DB-009, Dec 2026)."""
    if not request.user.has_perm("sla.run_sla_check"):
        raise PermissionDenied
    with record_job("check_sla", source=JobRun.Source.MANUAL) as run:
        result = services.run_check()
        run.message = f"{result.get('checked', 0)} checked (started by {request.user.username})"
    messages.success(request, "SLA check finished: {checked} ticket(s) checked, {new_breaches} new breach(es), "
                              "{escalations} escalation(s) fired.".format(checked=result.get("checked", 0),
                              new_breaches=result.get("new_breaches", 0), escalations=result.get("escalations", 0)))
    if result.get("errors"):
        messages.error(request, f"{result['errors']} ticket(s) could not be checked - see the server log.")
    return redirect("sla:overview")


# ------------------------------------------------------------------ policies
class PolicyListView(PermMixin, ListView):
    permission_required = "sla.view_slapolicy"
    template_name = "sla/policy_list.html"
    context_object_name = "policies"

    def get_queryset(self):
        return SLAPolicy.objects.select_related("calendar").prefetch_related("rules").order_by("-is_active", "name")


class PolicyDetailView(PermMixin, DetailView):
    permission_required = "sla.view_slapolicy"
    model = SLAPolicy
    template_name = "sla/policy_detail.html"
    context_object_name = "policy"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["rules"] = self.object.rules.select_related("notify_user").order_by("metric", "level")
        ctx["response_human"] = services.human_minutes(self.object.response_minutes)
        ctx["resolution_human"] = services.human_minutes(self.object.resolution_minutes)
        return ctx


class PolicyCreateView(PermMixin, CreateView):
    permission_required = "sla.add_slapolicy"
    form_class = PolicyForm
    template_name = "sla/form.html"

    def form_valid(self, form):
        changes = form_changes(form, creating=True)
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request, creating=True)
        messages.success(self.request, f"Policy “{self.object.name}” was created. It applies to new tickets.")
        return response

    def get_success_url(self):
        return reverse("sla:policy_detail", args=[self.object.pk])

    def get_context_data(self, **kwargs):
        return super().get_context_data(title="New SLA policy", back_url=reverse("sla:policy_list"), **kwargs)


class PolicyUpdateView(PermMixin, UpdateView):
    permission_required = "sla.change_slapolicy"
    model = SLAPolicy
    form_class = PolicyForm
    template_name = "sla/form.html"

    def form_valid(self, form):
        changes = form_changes(form)
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request)
        messages.success(self.request, f"Policy “{self.object.name}” was updated. Tickets already running keep their targets.")
        return response

    def get_success_url(self):
        return reverse("sla:policy_detail", args=[self.object.pk])

    def get_context_data(self, **kwargs):
        return super().get_context_data(title=f"Edit {self.object.name}", back_url=self.get_success_url(), **kwargs)


@login_required
@require_POST
def policy_toggle(request, pk):
    if not request.user.has_perm("sla.change_slapolicy"):
        raise PermissionDenied
    policy = get_object_or_404(SLAPolicy, pk=pk)
    if not policy.is_active and SLAPolicy.objects.filter(priority=policy.priority, is_active=True).exists():
        messages.error(request, "Another policy is already active for this priority. Deactivate it first.")
        return redirect("sla:policy_list")
    policy.is_active = not policy.is_active
    policy.save(update_fields=["is_active", "updated_at"])
    log_action(actor=request.user, action=AuditAction.ACTIVATE if policy.is_active else AuditAction.DEACTIVATE, obj=policy,
               changes={"is_active": [not policy.is_active, policy.is_active]}, request=request)
    messages.success(request, f"Policy “{policy.name}” was {'activated' if policy.is_active else 'deactivated'}.")
    return redirect("sla:policy_list")


# ------------------------------------------------------------------ escalation rules
class RuleCreateView(PermMixin, CreateView):
    permission_required = "sla.add_escalationrule"
    form_class = RuleForm
    template_name = "sla/form.html"

    def dispatch(self, request, *args, **kwargs):
        self.policy = get_object_or_404(SLAPolicy, pk=kwargs["pk"])
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["policy"] = self.policy
        return kwargs

    def form_valid(self, form):
        changes = form_changes(form, creating=True)
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request, creating=True)
        messages.success(self.request, "Escalation rule added.")
        return response

    def get_success_url(self):
        return reverse("sla:policy_detail", args=[self.policy.pk])

    def get_context_data(self, **kwargs):
        return super().get_context_data(title=f"New escalation rule - {self.policy.name}", back_url=self.get_success_url(), **kwargs)


class RuleUpdateView(PermMixin, UpdateView):
    permission_required = "sla.change_escalationrule"
    model = EscalationRule
    form_class = RuleForm
    template_name = "sla/form.html"

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs["policy"] = self.object.policy
        return kwargs

    def form_valid(self, form):
        changes = form_changes(form)
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request)
        messages.success(self.request, "Escalation rule updated. Rules that already fired are not repeated.")
        return response

    def get_success_url(self):
        return reverse("sla:policy_detail", args=[self.object.policy_id])

    def get_context_data(self, **kwargs):
        return super().get_context_data(title=f"Edit escalation rule - {self.object.policy.name}", back_url=self.get_success_url(), **kwargs)


@login_required
@require_POST
def rule_toggle(request, pk):
    if not request.user.has_perm("sla.change_escalationrule"):
        raise PermissionDenied
    rule = get_object_or_404(EscalationRule, pk=pk)
    rule.is_active = not rule.is_active
    rule.save(update_fields=["is_active", "updated_at"])
    log_action(actor=request.user, action=AuditAction.ACTIVATE if rule.is_active else AuditAction.DEACTIVATE, obj=rule,
               changes={"is_active": [not rule.is_active, rule.is_active]}, request=request)
    messages.success(request, f"Rule was {'activated' if rule.is_active else 'deactivated'}.")
    return redirect("sla:policy_detail", pk=rule.policy_id)


# ------------------------------------------------------------------ calendars + holidays
class CalendarListView(PermMixin, ListView):
    permission_required = "sla.view_slacalendar"
    template_name = "sla/calendar_list.html"
    context_object_name = "calendars"

    def get_queryset(self):
        return SLACalendar.objects.prefetch_related("holidays", "policies").order_by("-is_active", "name")


class CalendarDetailView(PermMixin, DetailView):
    permission_required = "sla.view_slacalendar"
    model = SLACalendar
    template_name = "sla/calendar_detail.html"
    context_object_name = "calendar"

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["holidays"] = self.object.holidays.all()
        ctx["today"] = timezone.localdate()
        if self.request.user.has_perm("sla.change_slacalendar"):
            ctx["holiday_form"] = HolidayForm(calendar=self.object)
        return ctx


class CalendarCreateView(PermMixin, CreateView):
    permission_required = "sla.add_slacalendar"
    form_class = CalendarForm
    template_name = "sla/form.html"

    def form_valid(self, form):
        changes = form_changes(form, creating=True)
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request, creating=True)
        messages.success(self.request, f"Calendar “{self.object.name}” was created.")
        return response

    def get_success_url(self):
        return reverse("sla:calendar_detail", args=[self.object.pk])

    def get_context_data(self, **kwargs):
        return super().get_context_data(title="New business calendar", back_url=reverse("sla:calendar_list"), **kwargs)


class CalendarUpdateView(PermMixin, UpdateView):
    permission_required = "sla.change_slacalendar"
    model = SLACalendar
    form_class = CalendarForm
    template_name = "sla/form.html"

    def form_valid(self, form):
        changes = form_changes(form)
        response = super().form_valid(form)
        log_changes(actor=self.request.user, obj=self.object, changes=changes, request=self.request)
        messages.success(self.request, f"Calendar “{self.object.name}” was updated. Due dates are recalculated by the next SLA check.")
        return response

    def get_success_url(self):
        return reverse("sla:calendar_detail", args=[self.object.pk])

    def get_context_data(self, **kwargs):
        return super().get_context_data(title=f"Edit {self.object.name}", back_url=self.get_success_url(), **kwargs)


@login_required
@require_POST
def holiday_add(request, pk):
    if not request.user.has_perm("sla.change_slacalendar"):
        raise PermissionDenied
    calendar = get_object_or_404(SLACalendar, pk=pk)
    form = HolidayForm(request.POST, calendar=calendar)
    if form.is_valid():
        holiday = form.save()
        log_action(actor=request.user, action=AuditAction.CREATE, obj=holiday,
                   changes={"date": [None, str(holiday.date)], "name": [None, holiday.name], "calendar": [None, calendar.name]}, request=request)
        messages.success(request, f"Holiday “{holiday.name}” added.")
    else:
        for field, errors in form.errors.items():
            for error in errors:
                messages.error(request, f"{form.fields[field].label or field}: {error}")
    return redirect("sla:calendar_detail", pk=pk)


@login_required
@require_POST
def holiday_remove(request, pk):
    if not request.user.has_perm("sla.change_slacalendar"):
        raise PermissionDenied
    holiday = get_object_or_404(SLAHoliday, pk=pk)
    calendar_id = holiday.calendar_id
    log_action(actor=request.user, action=AuditAction.DELETE, obj=holiday,
               changes={"date": [str(holiday.date), None], "name": [holiday.name, None], "calendar": [holiday.calendar.name, None]}, request=request)
    holiday.delete()
    messages.success(request, "Holiday removed.")
    return redirect("sla:calendar_detail", pk=calendar_id)
