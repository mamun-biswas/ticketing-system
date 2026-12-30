"""Who may see which tickets, comments, history rows and attachments, and who can be assigned tickets.

Read-only helpers, moved out of services.py (technical audit ARCH-004, Dec 2026); `services` re-exports them, so
`tickets.services.visible_tickets` etc. keep working.
"""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import connection
from django.db.models import Q

from apps.accounts.services import visible_users

from .models import CategoryHandlingDepartment, Ticket

User = get_user_model()


def sees_every_ticket(user):
    """True when `visible_tickets(user)` is every ticket (view_all_tickets and not a vendor user)."""
    return not getattr(user, "vendor_id", None) and user.has_perm("tickets.view_all_tickets")


def search_condition(user, text):
    """Condition for tickets whose number, title, description or requester's username/name contains `text`.

    PostgreSQL, people who see every ticket: the matching people are looked up first, so every part of the condition is
    about the ticket table alone and can use an index (number, title and description: migration tickets/0013). With
    the names in the joined user table PostgreSQL read all tickets - 300-370 ms at 100,000 tickets, now 0.2-40 ms for
    most searches (audit LT-08, 26 Dec 2026). Same tickets. SQLite, and people who see few tickets, keep the join."""
    ticket = Q(number__icontains=text) | Q(title__icontains=text) | Q(description__icontains=text)
    names = ("username", "first_name", "last_name")
    if connection.vendor == "postgresql" and sees_every_ticket(user):
        match = Q()
        for name in names:
            match |= Q(**{f"{name}__icontains": text})
        return ticket | Q(requester__in=list(User.objects.filter(match).order_by().values_list("pk", flat=True)))
    for name in names:
        ticket |= Q(**{f"requester__{name}__icontains": text})
    return ticket


def own_ticket_ids(user):
    """Sub-query: ids of tickets the user requested, created or is assigned to.

    Written as a UNION of three indexed look-ups instead of `requester OR created_by OR assignee`: SQLite cannot use
    the three indexes for that OR and read the whole ticket table (about 50 ms per query at 100,000 tickets); the UNION
    answers in about 1 ms on SQLite and PostgreSQL (audit QUERY-006, Dec 2026)."""
    base = Ticket.objects.order_by()
    return base.filter(requester=user).values("pk").union(base.filter(created_by=user).values("pk"),
                                                          base.filter(assignee=user).values("pk"))


def visible_ticket_ids(user):
    """Sub-query of the ids of `visible_tickets(user)`, for `ticket__in=` filters on other tables (same rows).

    Own tickets use the UNION form on every engine: inside another query PostgreSQL handles it better than the OR form
    that `visible_tickets` uses there (newest history of a requester's tickets 16-20 ms with the OR form, 4-5 ms with
    the UNION, 100,000 tickets; Phase 4, Dec 2026)."""
    if getattr(user, "vendor_id", None):
        return Ticket.objects.filter(vendor_id=user.vendor_id).values("pk")
    if sees_every_ticket(user):
        return Ticket.objects.values("pk")
    return own_ticket_ids(user)


def visible_tickets(user):
    """Tickets the user may see: everything with `view_all_tickets`, otherwise own/created/assigned."""
    qs = Ticket.objects.select_related("category", "subcategory", "requester", "assignee", "assignee__vendor", "vendor",
                                    "created_by")
    if getattr(user, "vendor_id", None):  # vendor users only ever see tickets assigned to their own vendor
        return qs.filter(vendor_id=user.vendor_id)
    if sees_every_ticket(user):
        return qs
    if connection.vendor == "postgresql":
        # PostgreSQL combines the three indexes for the OR itself (bitmap OR): 20-27 ms for a requester's ticket page
        # at 100,000 tickets, while the UNION form below made it join every ticket first (240-330 ms; audit QUERY-008,
        # Phase 4 Dec 2026). Same rows either way.
        return qs.filter(Q(requester=user) | Q(created_by=user) | Q(assignee=user))
    return qs.filter(pk__in=own_ticket_ids(user))  # same rows as requester | created_by | assignee (QUERY-006)


def can_see_ticket(user, ticket):
    """The same answer as `visible_tickets(user).filter(pk=ticket.pk).exists()`, from the ticket's fields, no query.

    Used where many (user, ticket) pairs are checked, e.g. SLA escalation recipients (audit PERF-005, Dec 2026). Keep it
    in step with `visible_tickets`; `tests/test_sla_check_cost.py` compares both for every role."""
    if getattr(user, "vendor_id", None):
        return ticket.vendor_id == user.vendor_id
    if sees_every_ticket(user):
        return True
    return user.pk in (ticket.requester_id, ticket.created_by_id, ticket.assignee_id)


def users_who_can_see(users, ticket):
    """The users from `users` for whom `can_see_ticket(user, ticket)` is true, in the same order (None skipped).

    Same rule as `can_see_ticket` / `visible_tickets`, but who holds `view_all_tickets` is read for everybody in one
    query instead of two permission queries per person: notification recipients of one ticket event used to cost about
    four queries each (137 queries to create one ticket with 32 recipients; load test 15 Dec 2026). Active superusers
    count as holding it, like `has_perm`; inactive users never do. `tests/test_ticket_notification_cost.py` compares the
    result with `visible_tickets` for every role."""
    people = [user for user in users if user is not None]
    own = {ticket.requester_id, ticket.created_by_id, ticket.assignee_id} - {None}
    if not any(not getattr(u, "vendor_id", None) and u.pk not in own for u in people):
        see_all = set()  # nobody's answer depends on the permission
    else:
        perm = Permission.objects.get(content_type__app_label="tickets", codename="view_all_tickets")
        see_all = set(User.objects.filter(is_active=True).filter(
            Q(is_superuser=True) | Q(groups__permissions=perm) | Q(user_permissions=perm)).values_list("pk", flat=True))
    result = []
    for user in people:
        if getattr(user, "vendor_id", None):
            allowed = ticket.vendor_id == user.vendor_id
        else:
            allowed = user.pk in see_all or user.pk in own
        if allowed:
            result.append(user)
    return result


# ---------------------------------------------------------------- handling departments (new-ticket alerts only)
# docs/NEW_TICKET_NOTIFICATION_RECIPIENTS.md (approved 16 Dec 2026). These helpers only READ the mapping; it decides who
# receives the "New ticket" notification and nothing else (not assignment, routing, visibility, permissions, SLA).

def handling_departments(ticket):
    """Ids of the ACTIVE departments that handle this ticket's new-ticket alert, or an empty set (= not mapped).

    The sub-category's own active departments win (Q1); if it has none - not mapped, or only inactive ones (U2) - the
    category's active departments are used; inactive departments are always ignored. Exact departments only: a
    sub-department counts only when it is mapped itself (D3)."""
    for category_id in (ticket.subcategory_id, ticket.category_id):
        if category_id:
            ids = set(CategoryHandlingDepartment.objects.filter(category_id=category_id, department__is_active=True)
                      .values_list("department_id", flat=True))
            if ids:
                return ids
    return set()


def ticket_assigners():
    """Active internal users holding `tickets.assign_ticket` (through a role or directly) - the same people as
    `notifications.services.users_with_permission("tickets", "assign_ticket")`, who receive "New ticket" today."""
    perm = Permission.objects.get(content_type__app_label="tickets", codename="assign_ticket")
    return User.objects.filter(is_active=True, vendor__isnull=True).filter(
        Q(groups__permissions=perm) | Q(user_permissions=perm)).distinct()


def category_handling_status(categories):
    """{category id: status} for showing the mapping on the category list and System status.

    status = {"own": [(department, active)], "effective": [active departments used], "source": "own" | "parent" |
    "none", "needs_attention": bool}. "none" = every assigner is notified (D4); "needs_attention" = departments are
    mapped but none of them has an active ticket assigner, so every assigner is notified for its tickets (Q2)."""
    categories = list(categories)
    ids = {c.pk for c in categories} | {c.parent_id for c in categories if c.parent_id}
    links = {}
    for link in CategoryHandlingDepartment.objects.filter(category_id__in=ids).select_related("department").order_by(
            "department__name"):
        links.setdefault(link.category_id, []).append(link.department)
    assigner_departments = set(ticket_assigners().exclude(department__isnull=True).values_list("department_id", flat=True))
    result = {}
    for category in categories:
        own = links.get(category.pk, [])
        active_own = [d for d in own if d.is_active]
        parent_active = [d for d in links.get(category.parent_id, []) if d.is_active] if category.parent_id else []
        if active_own:
            source, effective = "own", active_own
        elif parent_active:
            source, effective = "parent", parent_active
        else:
            source, effective = "none", []
        result[category.pk] = {
            "own": [(d, d.is_active) for d in own], "effective": effective, "source": source,
            "needs_attention": bool(effective) and not any(d.pk in assigner_departments for d in effective),
        }
    return result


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
