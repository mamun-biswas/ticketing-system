from datetime import timedelta, timezone as fixed_zone

from django.utils import timezone
from django.views.generic import DetailView, ListView

from .forms import AuditLogFilterForm, LoginHistoryFilterForm
from .models import AuditLog, LoginHistory
from .services import change_rows

PAGE_SIZE = 25

from apps.common.views import PageSizeMixin, PermMixin, filter_chips  # noqa: E402



from apps.common.views import querystring_without_page as _querystring  # noqa: E402


def _start_of(day):
    """Local midnight at the start of `day`, or None at the very ends of the calendar (no such moment in UTC)."""
    try:
        return timezone.make_aware(timezone.datetime.combine(day, timezone.datetime.min.time())).astimezone(fixed_zone.utc)
    except OverflowError:
        return None


def _apply_dates(qs, cd):
    """Entries from the start of the first day to the end of the last day, in local time.

    As a time range, so the `created_at` index is used. `created_at__date` converted the time of every entry to a date
    first: 2.3 s instead of about 0.02 s at 1,000,000 entries on SQLite (audit QUERY-011, Dec 2026). Same rows."""
    first, last = cd.get("date_from"), cd.get("date_to")
    if first and (start := _start_of(first)):
        qs = qs.filter(created_at__gte=start)
    if last and last < last.max and (end := _start_of(last + timedelta(days=1))):
        qs = qs.filter(created_at__lt=end)
    return qs


SEARCH_DEFAULT_DAYS = 90  # owner decision D3, 16 Dec 2026


class AuditLogListView(PermMixin, PageSizeMixin, ListView):
    permission_required = "audit_logs.view_auditlog"
    template_name = "audit_logs/auditlog_list.html"
    default_page_size = PAGE_SIZE
    PAGE_SIZES = (25, 50, 100)
    context_object_name = "logs"

    def get_queryset(self):
        qs = AuditLog.objects.select_related("content_type")
        self.filter_form = AuditLogFilterForm(self.request.GET)
        self.date_range, self.range_start = "all", None
        if self.filter_form.is_valid():
            cd = self.filter_form.cleaned_data
            if cd.get("date_from") or cd.get("date_to"):
                self.date_range = "custom"
            elif cd["q"] and self.request.GET.get("range") != "all":
                # Text search reads every entry in the range, so by default it covers the last 90 days (owner decision
                # D3, Dec 2026; audit QUERY-009). "All time" (range=all) or own dates search everything - nothing is
                # deleted or hidden, and browsing or a record's history (no search text) still shows all time.
                self.date_range = "last"
                self.range_start = timezone.localdate() - timedelta(days=SEARCH_DEFAULT_DAYS - 1)
                start = timezone.make_aware(timezone.datetime.combine(self.range_start, timezone.datetime.min.time()))
                qs = qs.filter(created_at__gte=start)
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
        params = self.request.GET.copy()
        params.pop("page", None)
        all_time, last_days = params.copy(), params.copy()
        all_time["range"] = "all"
        last_days.pop("range", None)
        searching = bool(self.filter_form.is_valid() and self.filter_form.cleaned_data.get("q"))
        return super().get_context_data(filter_form=self.filter_form, querystring=_querystring(self.request),
                                        filter_chips=chips, has_filters=bool(chips), date_range=self.date_range,
                                        range_start=self.range_start, range_days=SEARCH_DEFAULT_DAYS, searching=searching,
                                        all_time_url="?" + all_time.urlencode(), last_days_url="?" + last_days.urlencode(),
                                        **kwargs)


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
