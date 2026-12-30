"""People search for the long people lists of the ticket pages (audit QUERY-004 and PERF-010, Dec 2026).

`tickets.views` keeps the names, as for the other view modules (technical audit ARCH-004).
"""
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from . import services
from .forms import assignee_filter_people, can_choose_requester, matching_people, search_requesters, user_label


@login_required
@require_GET
def requester_search(request):
    """People matching `q` for the New ticket requester list (search mode, audit QUERY-004). Same permission and the
    same people as the form; never for vendor users (they never see the organisation's people)."""
    user = request.user
    if not can_choose_requester(user):
        raise PermissionDenied
    people, more = search_requesters(user, request.GET.get("q", "").strip()[:100])
    response = JsonResponse({"results": [{"id": u.pk, "text": user_label(u)} for u in people], "more": more})
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_GET
def assignee_search(request):
    """People matching `q` for the two assignee lists of the ticket list when they are long (audit PERF-010, 26 Dec 2026):
    `list=bulk` = the bulk bar (people the user may assign), otherwise the filter (assignees of tickets the user may see).
    Exactly the people of the full lists, with the same labels and permissions."""
    user = request.user
    if not user.has_perm("tickets.view_ticket"):  # as the ticket list itself
        raise PermissionDenied
    if request.GET.get("list") == "bulk":
        if "assign" not in services.bulk_actions(user).get("actions", {}):
            raise PermissionDenied
        people = services.assignable_users(user)
    else:
        people = assignee_filter_people(user, services.visible_tickets(user))
    people, more = matching_people(people, request.GET.get("q", "").strip()[:100], extra=("vendor__name",))
    response = JsonResponse({"results": [{"id": u.pk, "text": services.assignee_label(u)} for u in people], "more": more})
    response["Cache-Control"] = "private, no-store"
    return response
