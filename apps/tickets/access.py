"""Who may see which tickets, comments, history rows and attachments, and who can be assigned tickets.

Read-only helpers, moved out of services.py (technical audit ARCH-004, Dec 2026); `services` re-exports them, so
`tickets.services.visible_tickets` etc. keep working.
"""
from django.contrib.auth.models import Permission
from django.db.models import Q

from apps.accounts.services import visible_users

from .models import Ticket


def sees_every_ticket(user):
    """True when `visible_tickets(user)` is every ticket (view_all_tickets and not a vendor user)."""
    return not getattr(user, "vendor_id", None) and user.has_perm("tickets.view_all_tickets")


def visible_tickets(user):
    """Tickets the user may see: everything with `view_all_tickets`, otherwise own/created/assigned."""
    qs = Ticket.objects.select_related("category", "subcategory", "requester", "assignee", "assignee__vendor", "vendor",
                                    "created_by")
    if getattr(user, "vendor_id", None):  # vendor users only ever see tickets assigned to their own vendor
        return qs.filter(vendor_id=user.vendor_id)
    if sees_every_ticket(user):
        return qs
    return qs.filter(Q(requester=user) | Q(created_by=user) | Q(assignee=user))


def visible_comments(user, ticket):
    qs = ticket.comments.select_related("author").prefetch_related("attachments")
    if not user.has_perm("tickets.view_internal_note"):
        qs = qs.filter(is_internal=False)
    return qs


# History rows written by other modules carry their own visibility: field name -> permission needed to see the row.
# (e.g. the SLA module writes breach/escalation lines, the incident module writes link/resolve lines.)
GATED_HISTORY_FIELDS = {"sla": "sla.view_ticketsla", "incident": "incidents.view_incident",
                         "knowledge": "knowledge_base.view_internal_article"}


def visible_history(user, ticket):
    hidden = [field for field, perm in GATED_HISTORY_FIELDS.items() if not user.has_perm(perm)]
    qs = ticket.history.all()
    return qs.exclude(field__in=hidden) if hidden else qs


def visible_attachments(user):
    from .models import TicketAttachment as A
    qs = A.objects.select_related("ticket", "comment")
    if not user.has_perm("tickets.view_internal_note"):
        qs = qs.exclude(comment__is_internal=True)
    return qs


def assignable_users(actor):
    """Active users a ticket can be assigned to.

    * internal staff who can work on tickets (hold `tickets.change_ticket`);
    * vendor users of an *active* vendor who can update ticket progress (hold `tickets.change_ticket_status`, i.e. the
      "Vendor User" role). Assigning one of them also puts the ticket under their vendor (see `assign_ticket`), which
      is what makes the ticket visible to them.
    """
    work = Permission.objects.get(content_type__app_label="tickets", codename="change_ticket")
    progress = Permission.objects.get(content_type__app_label="tickets", codename="change_ticket_status")
    has = lambda perm: Q(is_superuser=True) | Q(groups__permissions=perm) | Q(user_permissions=perm)  # noqa: E731
    internal = Q(vendor__isnull=True) & has(work)
    vendor_staff = Q(vendor__isnull=False, vendor__status="active") & has(progress)
    qs = visible_users(actor).filter(is_active=True).filter(internal | vendor_staff)
    return qs.select_related("vendor").distinct().order_by("username")


def assignee_label(user, with_username=True):
    """How a person is shown where tickets are assigned: vendor users carry their vendor's name."""
    label = f"{user.display_name} ({user.username})" if with_username else user.display_name
    return f"{label} · {user.vendor.name}" if getattr(user, "vendor_id", None) else label
