"""Bulk actions on the ticket list (UI/UX audit M7), moved out of services.py (technical audit ARCH-004, Dec 2026).

Every ticket still goes through the normal services (permissions, history, audit, SLA and notification signals).
`tickets.services.BULK_LIMIT` / `bulk_actions` / `bulk_update` keep working (services hands them over on first use).
"""
import time

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction

from .access import assignable_users
from .models import Ticket
from .services import S, assign_ticket, change_status, status_permission, update_ticket_details

BULK_LIMIT = 100
# SQLite lets one connection write at a time, and a waiting one only looks again every few to 100 ms. Without a gap between
# the tickets it practically never got its turn: saves of other people waited 1.1 s for a 100-ticket action, with it 18 ms
# (longest 95 ms); the action itself takes 1.9 instead of 1.1 s (audit PERF-009, 26 Dec 2026). PostgreSQL needs no gap.
SQLITE_GAP_SECONDS = 0.005
BULK_STATUSES = (S.OPEN, S.IN_PROGRESS, S.PENDING, S.RESOLVED, S.CLOSED)


def bulk_actions(user):
    """Bulk actions the user may run from the ticket list. Organisation staff only: vendor users and requesters
    work ticket by ticket. Status targets are limited to those the user holds the permission for."""
    if not user.is_authenticated or getattr(user, "vendor_id", None) or not user.has_perm("tickets.change_ticket"):
        return {}
    actions = {}
    if user.has_perm("tickets.assign_ticket"):
        actions["assign"] = "Assign"
    actions["priority"] = "Set priority"
    statuses = [(s, S(s).label) for s in BULK_STATUSES if user.has_perm(status_permission(s))]
    if statuses:
        actions["status"] = "Change status"
    return {"actions": actions, "statuses": statuses}


def bulk_update(*, actor, tickets, action, value, note="", request=None):
    """Apply one action to many tickets. Every ticket goes through the normal service (permissions, history, audit,
    SLA and notification signals), each in its own transaction, so one refusal does not undo the others.
    Returns (updated, unchanged, skipped) where skipped is a list of (ticket number, reason)."""
    allowed = bulk_actions(actor)
    if action not in allowed.get("actions", {}):
        raise PermissionDenied
    assignee = None
    if action == "assign" and value != "none":
        assignee = assignable_users(actor).filter(pk=value).select_related("vendor").first() if str(value).isdigit() else None
        if assignee is None:
            raise ValidationError("Choose someone who can be assigned tickets.")
    if action == "priority" and value not in Ticket.Priority.values:
        raise ValidationError("Choose a priority.")
    if action == "status" and value not in dict(allowed["statuses"]):
        raise ValidationError("Choose a status you are allowed to set.")
    updated, unchanged, skipped = 0, 0, []
    gap = SQLITE_GAP_SECONDS if connection.vendor == "sqlite" and not connection.in_atomic_block else 0
    for position, ticket in enumerate(tickets):
        if gap and position:
            time.sleep(gap)
        try:
            with transaction.atomic():
                ticket = Ticket.objects.select_for_update(no_key=True).get(pk=ticket.pk)
                if action == "assign":
                    vendor = assignee.vendor if assignee is not None and assignee.vendor_id else ticket.vendor
                    changes = assign_ticket(ticket=ticket, actor=actor, assignee=assignee, vendor=vendor, request=request)
                elif action == "priority":
                    changes = update_ticket_details(ticket=ticket, actor=actor, title=ticket.title, description=ticket.description,
                                                    category=ticket.category, subcategory=ticket.subcategory, priority=value,
                                                    request=request)
                else:
                    if ticket.status == value:
                        changes = {}
                    else:
                        change_status(ticket=ticket, actor=actor, new_status=value, resolution=note, request=request)
                        changes = {"status": True}
        except ValidationError as exc:
            skipped.append((ticket.number, " ".join(exc.messages)))
            continue
        if changes:
            updated += 1
        else:
            unchanged += 1
    return updated, unchanged, skipped
