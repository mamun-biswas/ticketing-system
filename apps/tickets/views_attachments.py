"""Ticket attachments: preview and download (same access checks and audit for both). Moved out of views.py
(technical audit ARCH-004, Dec 2026); `tickets.views` re-exports them."""
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404
from django.urls import reverse

from apps.audit_logs.models import AuditAction
from apps.audit_logs.services import log_action
from apps.common import file_views

from . import services


def _visible_attachment(request, pk):
    if not request.user.has_perm("tickets.view_ticketattachment"):
        raise PermissionDenied
    visible_ids = services.visible_tickets(request.user).values("pk")
    return get_object_or_404(services.visible_attachments(request.user).filter(ticket__in=visible_ids), pk=pk)


@login_required
def attachment_preview(request, pk):
    """Preview of any ticket attachment before downloading (same access checks and audit as a download).
    The response is built by `apps.common.file_views.preview_response` (shared with knowledge-article attachments)."""
    attachment = _visible_attachment(request, pk)
    name = attachment.original_name
    file_views.previewable(name)
    path = file_views.stored_path(attachment.file)
    response = file_views.preview_response(request, path=path, name=name, cache_key=f"ticket-attachment-{attachment.pk}",
                                           download_url=reverse("tickets:attachment_download", args=[attachment.pk]))
    log_action(actor=request.user, action=AuditAction.DOWNLOAD, obj=attachment.ticket,
               changes={"file": [None, name], "mode": [None, "preview"]}, request=request)
    return response


@login_required
def attachment_download(request, pk):
    attachment = _visible_attachment(request, pk)
    response = file_views.download_response(attachment.file, attachment.original_name)
    log_action(actor=request.user, action=AuditAction.DOWNLOAD, obj=attachment.ticket,
               changes={"file": [None, attachment.original_name]}, request=request)
    return response
