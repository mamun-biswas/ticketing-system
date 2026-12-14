from datetime import timedelta

from django.utils import timezone
from django.views.generic import DetailView, ListView

from .forms import AuditLogFilterForm, LoginHistoryFilterForm
from .models import AuditLog, LoginHistory
from .services import change_rows

PAGE_SIZE = 25

from apps.common.views import PageSizeMixin, PermMixin, filter_chips  # noqa: E402



from apps.common.views import querystring_without_page as _querystring  # noqa: E402


def _apply_dates(qs, cd):
    if cd.get("date_from"):
        qs = qs.filter(created_at__date__gte=cd["date_from"])
    if cd.get("date_to"):
        qs = qs.filter(created_at__date__lte=cd["date_to"])
    return qs


class AuditLogListView(PermMixin, PageSizeMixin, ListView):
    permission_required = "audit_logs.view_auditlog"
    template_name = "audit_logs/auditlog_list.html"
    default_page_size = PAGE_SIZE
    PAGE_SIZES = (25, 50, 100)
    context_object_name = "logs"

    def get_queryset(self):
        qs = AuditLog.objects.select_related("content_type")
        self.filter_form = AuditLogFilterForm(self.request.GET)
        if self.filter_form.is_valid():
            cd = self.filter_form.cleaned_data
            if cd["q"]:
                qs = qs.filter(object_repr__icontains=cd["q"].strip())
            if cd["actor"]:
                qs = qs.filter(actor_username__icontains=cd["actor"].strip())
            if cd["action"]:
                qs = qs.filter(action=cd["action"])
            if cd["model"]:
                qs = qs.filter(content_type=cd["model"])
            if cd["object_id"]:
                qs = qs.filter(object_id=cd["object_id"].strip())
            qs = _apply_dates(qs, cd)
        return qs

    def get_context_data(self, **kwargs):
        chips = filter_chips(self.request, self.filter_form, ("q", "actor", "action", "model", "object_id", "date_from", "date_to"))
        return super().get_context_data(filter_form=self.filter_form, querystring=_querystring(self.request),
                                        filter_chips=chips, has_filters=bool(chips), **kwargs)


class AuditLogDetailView(PermMixin, DetailView):
    permission_required = "audit_logs.view_auditlog"
    template_name = "audit_logs/auditlog_detail.html"
    queryset = AuditLog.objects.select_related("content_type")
    context_object_name = "log"

    def get_context_data(self, **kwargs):
        return super().get_context_data(rows=change_rows(self.object), **kwargs)


class LoginHistoryListView(PermMixin, PageSizeMixin, ListView):
    permission_required = "audit_logs.view_loginhistory"
    template_name = "audit_logs/loginhistory_list.html"
    default_page_size = PAGE_SIZE
    PAGE_SIZES = (25, 50, 100)
    context_object_name = "events"

    def get_queryset(self):
        qs = LoginHistory.objects.all()
        self.filter_form = LoginHistoryFilterForm(self.request.GET)
        if self.filter_form.is_valid():
            cd = self.filter_form.cleaned_data
            if cd["q"]:
                qs = qs.filter(username_attempted__icontains=cd["q"].strip())
            if cd["event"]:
                qs = qs.filter(event=cd["event"])
            qs = _apply_dates(qs, cd)
        return qs

    def get_context_data(self, **kwargs):
        chips = filter_chips(self.request, self.filter_form, ("q", "event", "date_from", "date_to"))
        failed_24h = LoginHistory.objects.filter(event="login_failed", created_at__gte=timezone.now() - timedelta(hours=24)).count()
        return super().get_context_data(filter_form=self.filter_form, querystring=_querystring(self.request),
                                        filter_chips=chips, has_filters=bool(chips), failed_24h=failed_24h, **kwargs)
