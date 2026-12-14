from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django.views.generic import ListView
from django.contrib.auth.mixins import LoginRequiredMixin

from apps.audit_logs.services import form_changes, log_changes
from apps.common.views import querystring_without_page

from . import services
from .forms import PreferenceForm
from .models import Notification

PAGE_SIZE = 20


class NotificationListView(LoginRequiredMixin, ListView):
    """A user only ever sees their own notifications."""
    template_name = "notifications/notification_list.html"
    paginate_by = PAGE_SIZE
    context_object_name = "notifications"

    def get_queryset(self):
        qs = Notification.objects.filter(recipient=self.request.user)
        self.only_unread = self.request.GET.get("unread") == "1"
        return qs.filter(is_read=False) if self.only_unread else qs

    def get_context_data(self, **kwargs):
        return super().get_context_data(only_unread=self.only_unread, unread_total=services.unread_count(self.request.user),
                                        querystring=querystring_without_page(self.request), **kwargs)


def _own(request, pk):
    return get_object_or_404(Notification, pk=pk, recipient=request.user)


@login_required
def notification_open(request, pk):
    """Mark as read and go to the target page."""
    notification = _own(request, pk)
    services.mark_read(notification)
    return redirect(services.safe_link(notification.link) or "notifications:list")


@login_required
@require_POST
def notification_read(request, pk):
    services.mark_read(_own(request, pk))
    return redirect("notifications:list")


@login_required
@require_POST
def notification_read_all(request):
    count = services.mark_all_read(request.user)
    messages.success(request, f"{count} notification{'s' if count != 1 else ''} marked as read." if count else "Nothing to mark as read.")
    return redirect("notifications:list")


@login_required
def notification_settings(request):
    preference = services.get_preference(request.user)
    # bind on the HTTP method, not on "is POST empty": a form with every box unticked submits no fields
    form = PreferenceForm(request.POST if request.method == "POST" else None, instance=preference)
    if request.method == "POST" and form.is_valid():
        changes = form_changes(form)
        saved = form.save()
        log_changes(actor=request.user, obj=saved, changes=changes, request=request)
        messages.success(request, "Notification settings saved.")
        return redirect("notifications:settings")
    return render(request, "notifications/settings.html", {"form": form})
