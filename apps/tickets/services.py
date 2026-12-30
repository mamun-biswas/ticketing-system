"""Ticket business rules: numbering, workflow, assignment, comments, attachments. Visibility is in access.py and bulk
actions in bulk.py (technical audit ARCH-004, Dec 2026); both are still reachable as `services.<name>`.

Every state change writes (1) TicketHistory rows shown on the ticket and (2) an audit entry.
Views check permissions; these functions enforce the workflow rules and raise ValidationError.
"""
import logging

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.accounts.services import visible_users
from apps.audit_logs.models import AuditAction
from apps.audit_logs.services import log_action
from apps.common.locks import lock_and_refresh
from apps.common.stored_files import atomic_with_files, store_file
from apps.common.uploads import ValidatedUpload  # noqa: F401  (re-exported for type reference)

from . import signals
from .access import (GATED_HISTORY_FIELDS, assignable_users, assignee_label, can_see_ticket, category_handling_status,
                     handling_departments, sees_every_ticket, ticket_assigners, users_who_can_see, visible_attachments,
                     visible_comments, visible_history, visible_ticket_ids, visible_tickets)
from .models import Category, Ticket, TicketAttachment, TicketComment, TicketCounter, TicketHistory

logger = logging.getLogger(__name__)

S = Ticket.Status
ACTIVE_STATUSES = (S.NEW, S.OPEN, S.IN_PROGRESS, S.PENDING, S.REOPENED)
FINAL_STATUSES = (S.RESOLVED, S.CLOSED)
APPROVAL_STATUSES = (S.APPROVAL, S.REJECTED)  # outside the working queue: no SLA, no assignment, no status moves
REJECT_REASON_MIN = 5
WORKING_STATUSES = (S.OPEN, S.IN_PROGRESS, S.PENDING)

TRANSITIONS = {
    S.APPROVAL: set(),   # leaves only through approve_ticket / reject_ticket
    S.REJECTED: set(),   # final
    S.NEW: {S.OPEN, S.IN_PROGRESS, S.PENDING, S.RESOLVED, S.CLOSED},
    S.OPEN: {S.IN_PROGRESS, S.PENDING, S.RESOLVED, S.CLOSED},
    S.IN_PROGRESS: {S.OPEN, S.PENDING, S.RESOLVED, S.CLOSED},
    S.PENDING: {S.OPEN, S.IN_PROGRESS, S.RESOLVED, S.CLOSED},
    S.REOPENED: {S.OPEN, S.IN_PROGRESS, S.PENDING, S.RESOLVED, S.CLOSED},
    S.RESOLVED: {S.CLOSED, S.REOPENED},
    S.CLOSED: {S.REOPENED},
}


# ------------------------------------------------------------------ access: in access.py (audit ARCH-004), re-exported
REEXPORTED = (visible_users, GATED_HISTORY_FIELDS, assignable_users, assignee_label, sees_every_ticket, visible_attachments,
              visible_comments, visible_history, visible_ticket_ids, visible_tickets)


# ------------------------------------------------------------------ numbering
def next_ticket_number():
    year = timezone.localdate().year
    with transaction.atomic():
        counter, _ = TicketCounter.objects.select_for_update().get_or_create(year=year)
        counter.last_number += 1
        counter.save(update_fields=["last_number"])
    return f"TKT-{year}-{counter.last_number:06d}"


# ------------------------------------------------------------------ helpers
def _emit(signal, **kwargs):
    """Tell other modules about an event. A failing receiver is logged and never breaks the ticket action."""
    for receiver, response in signal.send_robust(sender=Ticket, **kwargs):
        if isinstance(response, Exception):
            logger.error("Receiver %r failed for %s", receiver, signal, exc_info=response)


def _display(value):
    if value is None:
        return ""
    return str(value)[:500]


def record_history(ticket, actor, field, old, new):
    return TicketHistory.objects.create(
        ticket=ticket, actor=actor, actor_username=actor.get_username() if actor else "system",
        field=field, old_value=_display(old), new_value=_display(new))


def _touch(ticket, *fields):
    ticket.save(update_fields=[*fields, "updated_at"])


def status_permission(new_status):
    """Permission needed to move a ticket INTO the given status (closing is separate from resolving)."""
    if new_status == S.REOPENED:
        return "tickets.reopen_ticket"
    if new_status == S.CLOSED:
        return "tickets.close_ticket"
    if new_status == S.RESOLVED:
        return "tickets.resolve_ticket"
    return "tickets.change_ticket_status"


def allowed_status_choices(user, ticket):
    """(value, label) pairs of statuses the user may move this ticket to."""
    return [(s, S(s).label) for s in S.values
            if s in TRANSITIONS.get(ticket.status, ()) and user.has_perm(status_permission(s))]


# ------------------------------------------------------------------ categories on the fly
def _get_or_create_category(name, parent, actor, request, created):
    existing = Category.objects.filter(parent=parent, name__iexact=name).first()
    if existing:
        if not existing.is_active:
            raise ValidationError(f"“{existing.name}” already exists but is inactive. Reactivate it under Ticket categories.")
        return existing
    try:
        with transaction.atomic():
            category = Category.objects.create(name=name, parent=parent)
    except IntegrityError:  # somebody else created it a moment ago (audit DB-010): use that one
        return Category.objects.get(parent=parent, name__iexact=name)
    changes = {"name": [None, name]}
    if parent:
        changes["parent"] = [None, parent.name]
    log_action(actor=actor, action=AuditAction.CREATE, obj=category, changes=changes, request=request)
    created.append(str(category))
    return category


@transaction.atomic
def ensure_categories(*, actor, category=None, subcategory=None, new_category="", new_subcategory="", request=None):
    """Create a category and/or subcategory typed on the ticket form. Returns (category, subcategory, created_labels).

    Requires `tickets.add_category`. Existing names (case-insensitive) are reused; inactive ones are rejected.
    """
    created = []
    new_category, new_subcategory = (new_category or "").strip(), (new_subcategory or "").strip()
    if (new_category or new_subcategory) and not actor.has_perm("tickets.add_category"):
        raise PermissionDenied
    if new_category:
        category = _get_or_create_category(new_category, None, actor, request, created)
    if new_subcategory:
        if category is None:
            raise ValidationError("Choose or enter a category before adding a subcategory.")
        subcategory = _get_or_create_category(new_subcategory, category, actor, request, created)
    return category, subcategory, created


# ------------------------------------------------------------------ create
@atomic_with_files()
def create_ticket(*, actor, requester, title, description, category, subcategory=None,
                  priority=Ticket.Priority.MEDIUM, upload=None, upload_info=None, uploads=None, request=None):
    """`uploads` = [(file, ValidatedUpload), ...]; `upload`/`upload_info` (one file) are still accepted.

    A ticket raised by a vendor user always belongs to that user and their vendor and starts as "Awaiting approval":
    no SLA, no assignment and no "new ticket" alert until someone with `approve_ticket` approves it.
    """
    from_vendor = bool(getattr(actor, "vendor_id", None))
    if from_vendor:
        requester, status, vendor = actor, S.APPROVAL, actor.vendor
    else:
        status, vendor = S.NEW, None
    ticket = Ticket.objects.create(
        number=next_ticket_number(), title=title.strip(), description=description.strip(), category=category,
        subcategory=subcategory, priority=priority, requester=requester, created_by=actor, status=status,
        vendor=vendor, requires_approval=from_vendor)
    record_history(ticket, actor, "status", "", S(status).label)
    changes = {"title": [None, ticket.title], "category": [None, str(category)], "priority": [None, ticket.get_priority_display()],
               "requester": [None, requester.get_username()]}
    if subcategory:
        changes["subcategory"] = [None, subcategory.name]
    names = _store_attachments(ticket=ticket, comment=None, uploads=_upload_list(upload, upload_info, uploads),
                               actor=actor)
    if names:
        changes["attachment"] = [None, ", ".join(names)]
    if from_vendor:
        changes["status"] = [None, S.APPROVAL.label]
        changes["vendor"] = [None, vendor.name]
    log_action(actor=actor, action=AuditAction.CREATE, obj=ticket, changes=changes, request=request)
    _emit(signals.ticket_submitted if from_vendor else signals.ticket_created, ticket=ticket, actor=actor)
    return ticket


# ------------------------------------------------------------------ approval of vendor-raised tickets
def _refuse_if_rejected(ticket):
    if ticket.status == S.REJECTED:
        raise ValidationError("This ticket was not approved and is read-only. Raise a new ticket if needed.")


def can_approve(user, ticket=None):
    """Organisation staff with `approve_ticket` (never a vendor user, whatever their permissions)."""
    if getattr(user, "vendor_id", None) or not user.has_perm("tickets.approve_ticket"):
        return False
    return ticket is None or ticket.status == S.APPROVAL


def awaiting_approval(user):
    return visible_tickets(user).filter(status=S.APPROVAL)


def _check_approver(ticket, actor):
    if getattr(actor, "vendor_id", None) or not actor.has_perm("tickets.approve_ticket"):
        raise PermissionDenied
    if ticket.status != S.APPROVAL:
        raise ValidationError("This ticket is not awaiting approval.")


@transaction.atomic
def approve_ticket(*, ticket, actor, priority=None, request=None):
    """Accept a vendor-raised ticket: it becomes New (normal queue, SLA starts now). Priority may be set here."""
    ticket = Ticket.objects.select_for_update(no_key=True).get(pk=ticket.pk)
    _check_approver(ticket, actor)
    now = timezone.now()
    changes = {"status": [S.APPROVAL.label, S.NEW.label]}
    record_history(ticket, actor, "status", S.APPROVAL.label, S.NEW.label)
    fields = ["status", "reviewed_by", "reviewed_at"]
    if priority and priority != ticket.priority:
        if priority not in Ticket.Priority.values:
            raise ValidationError("Choose a valid priority.")
        record_history(ticket, actor, "priority", ticket.get_priority_display(), Ticket.Priority(priority).label)
        changes["priority"] = [ticket.get_priority_display(), Ticket.Priority(priority).label]
        ticket.priority = priority
        fields.append("priority")
    ticket.status, ticket.reviewed_by, ticket.reviewed_at = S.NEW, actor, now
    _touch(ticket, *fields)
    log_action(actor=actor, action=AuditAction.APPROVE, obj=ticket, changes=changes, request=request)
    _emit(signals.ticket_approved, ticket=ticket, actor=actor)
    return ticket


@transaction.atomic
def reject_ticket(*, ticket, actor, reason, request=None):
    """Turn down a vendor-raised ticket. The reason is posted as a public reply (the vendor sees it); final."""
    ticket = Ticket.objects.select_for_update(no_key=True).get(pk=ticket.pk)
    _check_approver(ticket, actor)
    reason = (reason or "").strip()
    if len(reason) < REJECT_REASON_MIN:
        raise ValidationError("Please explain why the ticket is not approved.")
    now = timezone.now()
    TicketComment.objects.create(ticket=ticket, author=actor, body=f"Not approved: {reason}", is_internal=False)
    record_history(ticket, actor, "status", S.APPROVAL.label, S.REJECTED.label)
    ticket.status, ticket.reviewed_by, ticket.reviewed_at = S.REJECTED, actor, now
    _touch(ticket, "status", "reviewed_by", "reviewed_at")
    log_action(actor=actor, action=AuditAction.REJECT, obj=ticket,
               changes={"status": [S.APPROVAL.label, S.REJECTED.label]}, request=request)
    _emit(signals.ticket_rejected, ticket=ticket, actor=actor)
    return ticket


def _upload_list(upload, upload_info, uploads):
    items = list(uploads or [])
    if upload is not None:
        items.append((upload, upload_info))
    return items


def _store_attachments(*, ticket, comment, uploads, actor):
    """Store every (file, ValidatedUpload) pair; returns the display names (for the audit entry)."""
    for upload, info in uploads:
        _store_attachment(ticket=ticket, comment=comment, upload=upload, info=info, actor=actor)
    return [info.display_name for _, info in uploads]


def _store_attachment(*, ticket, comment, upload, info, actor):
    attachment = TicketAttachment(ticket=ticket, comment=comment, file=upload, original_name=info.display_name,
                                  content_type=info.content_type, size=info.size, uploaded_by=actor)
    store_file(attachment)
    attachment.save()
    return attachment


# ------------------------------------------------------------------ edit details
@transaction.atomic
def update_ticket_details(*, ticket, actor, title, description, category, subcategory, priority, request=None):
    lock_and_refresh(ticket)
    _refuse_if_rejected(ticket)
    if ticket.is_closed:
        raise ValidationError("A closed ticket cannot be edited. Reopen it first.")
    new = {"title": title.strip(), "description": description.strip(), "category": category,
           "subcategory": subcategory, "priority": priority}
    labels = {"title": "title", "description": "description", "category": "category",
              "subcategory": "subcategory", "priority": "priority"}
    changes = {}
    for field, value in new.items():
        old = getattr(ticket, field)
        if old != value:
            shown_old = ticket.get_priority_display() if field == "priority" else old
            setattr(ticket, field, value)
            shown_new = Ticket.Priority(value).label if field == "priority" else value
            record_history(ticket, actor, labels[field], shown_old, shown_new)
            if field == "description":
                changes[field] = ["(changed)", "(changed)"]
            else:
                changes[field] = [_display(shown_old) or None, _display(shown_new) or None]
    if changes:
        ticket.full_clean(exclude=["number", "requester", "created_by", "assignee", "vendor"])
        _touch(ticket, *new.keys())
        log_action(actor=actor, action=AuditAction.UPDATE, obj=ticket, changes=changes, request=request)
        _emit(signals.ticket_updated, ticket=ticket, actor=actor, changes=changes)
    return changes


# ------------------------------------------------------------------ assignment
@transaction.atomic
def assign_ticket(*, ticket, actor, assignee, vendor, request=None, check_assignable=True):
    """Set assignee and/or vendor. A NEW ticket becomes OPEN when it gets an assignee."""
    lock_and_refresh(ticket)
    _refuse_if_rejected(ticket)
    if ticket.is_closed:
        raise ValidationError("A closed ticket cannot be reassigned. Reopen it first.")
    if ticket.status == S.APPROVAL:
        raise ValidationError("This ticket is awaiting approval. Approve it before assigning it.")
    old_assignee, old_vendor = ticket.assignee, ticket.vendor
    vendor = _vendor_for_assignee(ticket, assignee, vendor)
    changes, update_fields = {}, []
    if assignee != ticket.assignee:
        if assignee is not None and check_assignable and not assignable_users(actor).filter(pk=assignee.pk).exists():
            raise ValidationError("The selected user cannot be assigned tickets.")
        record_history(ticket, actor, "assignee", ticket.assignee.get_username() if ticket.assignee else "",
                       assignee.get_username() if assignee else "Unassigned")
        changes["assignee"] = [ticket.assignee.get_username() if ticket.assignee else None,
                               assignee.get_username() if assignee else None]
        ticket.assignee = assignee
        update_fields.append("assignee")
    if vendor != ticket.vendor:
        if vendor is not None and vendor.status != "active":
            raise ValidationError("Only active vendors can be assigned.")
        record_history(ticket, actor, "vendor", ticket.vendor.name if ticket.vendor else "", vendor.name if vendor else "None")
        changes["vendor"] = [ticket.vendor.name if ticket.vendor else None, vendor.name if vendor else None]
        ticket.vendor = vendor
        update_fields.append("vendor")
    if assignee is not None and "assignee" in changes and ticket.status == S.NEW:
        record_history(ticket, actor, "status", S.NEW.label, S.OPEN.label)
        changes["status"] = [S.NEW.label, S.OPEN.label]
        ticket.status = S.OPEN
        update_fields.append("status")
    if changes:
        _touch(ticket, *update_fields)
        log_action(actor=actor, action=AuditAction.ASSIGN, obj=ticket, changes=changes, request=request)
        _emit(signals.ticket_assigned, ticket=ticket, actor=actor, old_assignee=old_assignee, old_vendor=old_vendor)
    return changes


@transaction.atomic
def take_ticket(*, ticket, actor, request=None):
    """Self-assignment: only while nobody has the ticket (checked under the lock, audit DB-010)."""
    lock_and_refresh(ticket)
    if ticket.assignee_id:
        raise ValidationError("This ticket is already assigned.")
    return assign_ticket(ticket=ticket, actor=actor, assignee=actor, vendor=ticket.vendor, request=request,
                         check_assignable=False)


def _vendor_for_assignee(ticket, assignee, vendor):
    """A ticket handled by a vendor user must belong to that user's vendor (vendor users only see their vendor's
    tickets). Choosing a vendor user with no vendor selected fills the vendor in; a different vendor is refused."""
    if assignee is None or not assignee.vendor_id:
        return vendor
    if vendor is None and assignee != ticket.assignee:
        return assignee.vendor
    if vendor is None or vendor.pk != assignee.vendor_id:
        raise ValidationError(
            f"{assignee.display_name} works for {assignee.vendor.name}, so the ticket's vendor must be "
            f"{assignee.vendor.name}. Choose that vendor, or assign someone else first.")
    return vendor


# ------------------------------------------------------------------ status workflow
@transaction.atomic
def change_status(*, ticket, actor, new_status, resolution="", reason="", request=None):
    lock_and_refresh(ticket)
    old = ticket.status
    if new_status == old:
        raise ValidationError("The ticket already has this status.")
    if new_status not in TRANSITIONS.get(old, ()):
        raise ValidationError(f"A {S(old).label.lower()} ticket cannot be changed to {S(new_status).label.lower()}.")
    resolution, reason = (resolution or "").strip(), (reason or "").strip()
    now = timezone.now()
    fields = ["status"]
    if new_status in FINAL_STATUSES:
        if resolution:
            ticket.resolution = resolution
            fields.append("resolution")
        elif not ticket.resolution:
            raise ValidationError("A resolution description is required to resolve or close a ticket.")
        if new_status == S.RESOLVED:
            ticket.resolved_at = now
            fields.append("resolved_at")
        else:
            ticket.closed_at = now
            fields.append("closed_at")
            if not ticket.resolved_at:
                ticket.resolved_at = now
                fields.append("resolved_at")
    if new_status == S.REOPENED:
        if not reason:
            raise ValidationError("Please give a reason for reopening the ticket.")
        ticket.resolved_at = ticket.closed_at = None
        fields += ["resolved_at", "closed_at"]
    ticket.status = new_status
    _touch(ticket, *fields)
    record_history(ticket, actor, "status", S(old).label, S(new_status).label)
    changes = {"status": [S(old).label, S(new_status).label]}
    if new_status in FINAL_STATUSES and resolution:
        record_history(ticket, actor, "resolution", "", resolution)
        changes["resolution"] = [None, "(set)"]
    if new_status == S.REOPENED:
        TicketComment.objects.create(ticket=ticket, author=actor, body=f"Reopened: {reason}")
    action = AuditAction.REOPEN if new_status == S.REOPENED else AuditAction.STATUS_CHANGE
    log_action(actor=actor, action=action, obj=ticket, changes=changes, request=request)
    _emit(signals.ticket_status_changed, ticket=ticket, actor=actor, old_status=old, new_status=new_status)
    return ticket


# ------------------------------------------------------------------ comments
@atomic_with_files()
def add_comment(*, ticket, author, body, is_internal=False, upload=None, upload_info=None, uploads=None,
                request=None):
    lock_and_refresh(ticket)
    _refuse_if_rejected(ticket)
    if ticket.is_closed:
        raise ValidationError("This ticket is closed. Reopen it to add comments.")
    comment = TicketComment.objects.create(ticket=ticket, author=author, body=body.strip(), is_internal=is_internal)
    changes = {"visibility": [None, "internal note" if is_internal else "public comment"]}
    names = _store_attachments(ticket=ticket, comment=comment, uploads=_upload_list(upload, upload_info, uploads),
                               actor=author)
    if names:
        changes["attachment"] = [None, ", ".join(names)]
    _touch(ticket)
    log_action(actor=author, action=AuditAction.COMMENT, obj=ticket, changes=changes, request=request)
    _emit(signals.ticket_commented, ticket=ticket, actor=author, comment=comment)
    return comment


# ------------------------------------------------------------------ vendor statistics
def vendor_ticket_stats(vendor, user):
    qs = visible_tickets(user).filter(vendor=vendor)
    total = qs.count()
    active = qs.filter(status__in=ACTIVE_STATUSES).count()
    return {"total": total, "active": active, "resolved": qs.filter(status=S.RESOLVED).count(),
            "closed": qs.filter(status=S.CLOSED).count(), "critical": qs.filter(status__in=ACTIVE_STATUSES, priority="critical").count()}


# ------------------------------------------------------------------ bulk actions (in bulk.py, audit ARCH-004)
_BULK_NAMES = ("BULK_LIMIT", "BULK_STATUSES", "bulk_actions", "bulk_update")


def __getattr__(name):
    """`services.bulk_actions` etc. still work; loaded on first use (bulk.py itself uses this module)."""
    if name in _BULK_NAMES:
        from . import bulk
        return getattr(bulk, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
