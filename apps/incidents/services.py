"""Incident business rules: numbering, visibility, workflow, ownership, timeline, ticket links, documentation.

Every change writes (1) timeline rows shown on the incident, (2) an audit entry, and (3) ticket-history rows on linked
tickets where relevant. Views check permissions; these functions enforce the rules and raise ValidationError.
"""
import logging
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.accounts.services import visible_users
from apps.audit_logs.models import AuditAction
from apps.audit_logs.services import log_action
from apps.common.locks import lock_and_refresh
from apps.tickets import services as ticket_services
from apps.vendors.models import Vendor

from . import signals
from .models import Incident, IncidentCounter, IncidentTicket, IncidentUpdate

logger = logging.getLogger(__name__)
User = get_user_model()
S = Incident.Status
ACTIVE_STATUSES = (S.NEW, S.INVESTIGATING, S.IDENTIFIED, S.MONITORING)
WORKING_STATUSES = (S.INVESTIGATING, S.IDENTIFIED, S.MONITORING)
MAJOR_SEVERITIES = (Incident.Severity.SEV1, Incident.Severity.SEV2)
FUTURE_TOLERANCE = timedelta(minutes=5)

TRANSITIONS = {
    S.NEW: {S.INVESTIGATING, S.IDENTIFIED, S.MONITORING, S.RESOLVED},
    S.INVESTIGATING: {S.IDENTIFIED, S.MONITORING, S.RESOLVED},
    S.IDENTIFIED: {S.INVESTIGATING, S.MONITORING, S.RESOLVED},
    S.MONITORING: {S.INVESTIGATING, S.IDENTIFIED, S.RESOLVED},
    S.RESOLVED: {S.CLOSED, S.INVESTIGATING},   # resolved -> investigating = reopen
    S.CLOSED: {S.INVESTIGATING},               # closed -> investigating = reopen
}


# ------------------------------------------------------------------ access
def visible_incidents(user):
    """Incidents the user may see: everything, except vendor users who only see incidents of their own vendor."""
    qs = Incident.objects.select_related("owner", "vendor", "reported_by")
    if getattr(user, "vendor_id", None):
        return qs.filter(vendor_id=user.vendor_id)
    return qs


def can_view(user, incident):
    return user.has_perm("incidents.view_incident") and visible_incidents(user).filter(pk=incident.pk).exists()


def vendor_viewers(incident):
    """Active users of the incident's vendor who may open it (the vendor side of `can_view`, in one query). Nobody while
    the vendor is not active: its users cannot sign in either."""
    if not incident.vendor_id:
        return User.objects.none()
    perm = Permission.objects.get(content_type__app_label="incidents", codename="view_incident")
    return User.objects.filter(vendor_id=incident.vendor_id, vendor__status=Vendor.Status.ACTIVE, is_active=True).filter(
        Q(is_superuser=True) | Q(groups__permissions=perm) | Q(user_permissions=perm)).distinct()


def assignable_owners(actor):
    """Active internal users who can work incidents (hold `incidents.change_incident`)."""
    perm = Permission.objects.get(content_type__app_label="incidents", codename="change_incident")
    qs = visible_users(actor).filter(is_active=True, vendor__isnull=True)
    return qs.filter(Q(is_superuser=True) | Q(groups__permissions=perm) | Q(user_permissions=perm)).distinct().order_by("username")


def status_permission(current, new):
    """Permission needed for a status move (reopening, resolving and closing are separate from working on it)."""
    if new == S.INVESTIGATING and current in (S.RESOLVED, S.CLOSED):
        return "incidents.reopen_incident"
    if new == S.RESOLVED:
        return "incidents.resolve_incident"
    if new == S.CLOSED:
        return "incidents.close_incident"
    return "incidents.change_incident"


def allowed_status_choices(user, incident):
    return [(s, S(s).label) for s in S.values
            if s in TRANSITIONS.get(incident.status, ()) and user.has_perm(status_permission(incident.status, s))]


# ------------------------------------------------------------------ helpers
def next_incident_number():
    year = timezone.localdate().year
    with transaction.atomic():
        counter, _ = IncidentCounter.objects.select_for_update().get_or_create(year=year)
        counter.last_number += 1
        counter.save(update_fields=["last_number"])
    return f"INC-{year}-{counter.last_number:06d}"


def _emit(signal, **kwargs):
    for receiver, response in signal.send_robust(sender=Incident, **kwargs):
        if isinstance(response, Exception):
            logger.error("Receiver %r failed for %s", receiver, signal, exc_info=response)


def _short(value, limit=500):
    return "" if value is None else str(value)[:limit]


def record_change(incident, actor, field, old, new):
    return IncidentUpdate.objects.create(
        incident=incident, author=actor, author_username=actor.get_username() if actor else "system",
        kind=IncidentUpdate.Kind.CHANGE, field=field, old_value=_short(old), new_value=_short(new))


def _touch(incident, *fields):
    incident.save(update_fields=[*fields, "updated_at"])


def _check_started_at(started_at):
    if started_at and started_at > timezone.now() + FUTURE_TOLERANCE:
        raise ValidationError("The start time cannot be in the future.")


def _check_vendor(vendor, current=None):
    if vendor is not None and vendor != current and vendor.status != Vendor.Status.ACTIVE:
        raise ValidationError("Only active vendors can be assigned.")


# ------------------------------------------------------------------ declare
@transaction.atomic
def declare_incident(*, actor, title, description, severity=Incident.Severity.SEV3, affected_service="", impact="",
                     started_at=None, vendor=None, owner=None, tickets=(), request=None):
    _check_started_at(started_at)
    _check_vendor(vendor)
    if owner is not None and not assignable_owners(actor).filter(pk=owner.pk).exists():
        raise ValidationError("The selected user cannot own incidents.")
    incident = Incident.objects.create(
        number=next_incident_number(), title=title.strip(), description=description.strip(), severity=severity,
        affected_service=(affected_service or "").strip(), impact=(impact or "").strip(), reported_by=actor,
        started_at=started_at or timezone.now(), vendor=vendor, owner=owner,
        status=S.INVESTIGATING if owner else S.NEW)
    record_change(incident, actor, "status", "", incident.get_status_display())
    changes = {"title": [None, incident.title], "severity": [None, incident.get_severity_display()]}
    if incident.affected_service:
        changes["affected_service"] = [None, incident.affected_service]
    if owner:
        record_change(incident, actor, "owner", "", owner.get_username())
        changes["owner"] = [None, owner.get_username()]
    if vendor:
        record_change(incident, actor, "vendor", "", vendor.name)
        changes["vendor"] = [None, vendor.name]
    for ticket in tickets:
        _link(incident, ticket, actor)
        changes.setdefault("linked_tickets", [None, []])[1].append(ticket.number)
    log_action(actor=actor, action=AuditAction.CREATE, obj=incident, changes=changes, request=request)
    _emit(signals.incident_declared, incident=incident, actor=actor)
    return incident


# ------------------------------------------------------------------ edit details / documentation
@transaction.atomic
def update_details(*, incident, actor, title, description, severity, affected_service, impact, started_at, request=None):
    lock_and_refresh(incident)
    if incident.is_closed:
        raise ValidationError("A closed incident cannot be edited. Reopen it first.")
    _check_started_at(started_at)
    if started_at and incident.resolved_at and started_at > incident.resolved_at:
        raise ValidationError("The start time cannot be after the resolution time.")
    new = {"title": title.strip(), "description": description.strip(), "severity": severity,
           "affected_service": (affected_service or "").strip(), "impact": (impact or "").strip(), "started_at": started_at}
    changes = {}
    for field, value in new.items():
        old = getattr(incident, field)
        if value is None or old == value:
            continue
        setattr(incident, field, value)
        if field == "severity":
            shown_old, shown_new = Incident.Severity(old).label, Incident.Severity(value).label
        elif field == "started_at":
            shown_old, shown_new = timezone.localtime(old).strftime("%d %b %Y %H:%M"), timezone.localtime(value).strftime("%d %b %Y %H:%M")
        elif field in ("description", "impact"):
            shown_old = shown_new = "(changed)"
        else:
            shown_old, shown_new = old, value
        record_change(incident, actor, field.replace("_", " "), shown_old, shown_new)
        changes[field] = [_short(shown_old) or None, _short(shown_new) or None]
    if changes:
        _touch(incident, *new.keys())
        log_action(actor=actor, action=AuditAction.UPDATE, obj=incident, changes=changes, request=request)
    return changes


@transaction.atomic
def update_documentation(*, incident, actor, resolution_notes, root_cause, preventive_actions, request=None):
    """Write or amend the resolution documentation (allowed at any time, also after closing, for post-incident review)."""
    lock_and_refresh(incident)
    new = {"resolution_notes": (resolution_notes or "").strip(), "root_cause": (root_cause or "").strip(),
           "preventive_actions": (preventive_actions or "").strip()}
    changes = {}
    for field, value in new.items():
        if getattr(incident, field) != value:
            setattr(incident, field, value)
            changes[field] = ["(changed)" if getattr(incident, field) else None, "(changed)" if value else "(cleared)"]
            record_change(incident, actor, field.replace("_", " "), "", "updated" if value else "cleared")
    if changes:
        _touch(incident, *new.keys())
        log_action(actor=actor, action=AuditAction.UPDATE, obj=incident, changes=changes, request=request)
    return changes


# ------------------------------------------------------------------ ownership
@transaction.atomic
def assign_incident(*, incident, actor, owner, vendor, request=None, check_assignable=True):
    """Set owner and/or vendor. A NEW incident becomes INVESTIGATING when it gets an owner."""
    lock_and_refresh(incident)
    if incident.is_closed:
        raise ValidationError("A closed incident cannot be reassigned. Reopen it first.")
    old_owner, old_vendor = incident.owner, incident.vendor
    changes, fields = {}, []
    if owner != old_owner:
        if owner is not None and check_assignable and not assignable_owners(actor).filter(pk=owner.pk).exists():
            raise ValidationError("The selected user cannot own incidents.")
        record_change(incident, actor, "owner", old_owner.get_username() if old_owner else "", owner.get_username() if owner else "Unassigned")
        changes["owner"] = [old_owner.get_username() if old_owner else None, owner.get_username() if owner else None]
        incident.owner = owner
        fields.append("owner")
    if vendor != old_vendor:
        _check_vendor(vendor, old_vendor)
        record_change(incident, actor, "vendor", old_vendor.name if old_vendor else "", vendor.name if vendor else "None")
        changes["vendor"] = [old_vendor.name if old_vendor else None, vendor.name if vendor else None]
        incident.vendor = vendor
        fields.append("vendor")
    if owner is not None and "owner" in changes and incident.status == S.NEW:
        record_change(incident, actor, "status", S.NEW.label, S.INVESTIGATING.label)
        changes["status"] = [S.NEW.label, S.INVESTIGATING.label]
        incident.status = S.INVESTIGATING
        fields.append("status")
    if changes:
        _touch(incident, *fields)
        log_action(actor=actor, action=AuditAction.ASSIGN, obj=incident, changes=changes, request=request)
        _emit(signals.incident_assigned, incident=incident, actor=actor, old_owner=old_owner, old_vendor=old_vendor)
    return changes


@transaction.atomic
def take_incident(*, incident, actor, request=None):
    """Become the owner: only while nobody owns the incident (checked under the lock, audit DB-010)."""
    lock_and_refresh(incident)
    if incident.owner_id:
        raise ValidationError("This incident already has an owner.")
    return assign_incident(incident=incident, actor=actor, owner=actor, vendor=incident.vendor, request=request,
                           check_assignable=False)


# ------------------------------------------------------------------ workflow
@transaction.atomic
def change_status(*, incident, actor, new_status, resolution_notes="", root_cause="", preventive_actions="", reason="", request=None):
    lock_and_refresh(incident)
    old = incident.status
    if new_status == old:
        raise ValidationError("The incident already has this status.")
    if new_status not in TRANSITIONS.get(old, ()):
        raise ValidationError(f"A {S(old).label.lower()} incident cannot be changed to {S(new_status).label.lower()}.")
    resolution_notes, root_cause = (resolution_notes or "").strip(), (root_cause or "").strip()
    preventive_actions, reason = (preventive_actions or "").strip(), (reason or "").strip()
    reopening = new_status == S.INVESTIGATING and old in (S.RESOLVED, S.CLOSED)
    now = timezone.now()
    fields = ["status"]
    docs = {"resolution_notes": resolution_notes, "root_cause": root_cause, "preventive_actions": preventive_actions}
    if new_status == S.RESOLVED and not (resolution_notes or incident.resolution_notes):
        raise ValidationError("Describe how the incident was resolved (resolution notes) before resolving it.")
    if new_status == S.CLOSED and incident.severity in MAJOR_SEVERITIES and not (root_cause or incident.root_cause):
        raise ValidationError("SEV1 and SEV2 incidents need a documented root cause before they can be closed.")
    if reopening and not reason:
        raise ValidationError("Please give a reason for reopening the incident.")
    if new_status in (S.RESOLVED, S.CLOSED):
        for field, value in docs.items():
            if value and value != getattr(incident, field):
                setattr(incident, field, value)
                fields.append(field)
                record_change(incident, actor, field.replace("_", " "), "", "updated")
    if new_status == S.RESOLVED:
        incident.resolved_at = now
        fields.append("resolved_at")
    elif new_status == S.CLOSED:
        incident.closed_at = now
        fields.append("closed_at")
    elif reopening:
        incident.resolved_at = incident.closed_at = None
        fields += ["resolved_at", "closed_at"]
    incident.status = new_status
    _touch(incident, *fields)
    record_change(incident, actor, "status", S(old).label, S(new_status).label)
    if reopening:
        IncidentUpdate.objects.create(incident=incident, author=actor, author_username=actor.get_username(),
                                      kind=IncidentUpdate.Kind.COMMENT, message=f"Reopened: {reason}")
    if new_status == S.RESOLVED or reopening:
        word = "resolved" if new_status == S.RESOLVED else "reopened"
        for ticket in incident.tickets.all():
            ticket_services.record_history(ticket, actor, "incident", "", f"{incident.number} {word}")
    log_action(actor=actor, action=AuditAction.REOPEN if reopening else AuditAction.STATUS_CHANGE, obj=incident,
               changes={"status": [S(old).label, S(new_status).label]}, request=request)
    _emit(signals.incident_status_changed, incident=incident, actor=actor, old_status=old, new_status=new_status)
    return incident


# ------------------------------------------------------------------ timeline updates
@transaction.atomic
def add_update(*, incident, author, message, request=None):
    """Post an update on the timeline. Vendor users: only while the incident is assigned to their own vendor (checked
    under the lock - staff may have moved it to another vendor since the page was opened)."""
    lock_and_refresh(incident)
    if getattr(author, "vendor_id", None) and incident.vendor_id != author.vendor_id:
        raise ValidationError("This incident is no longer assigned to your organisation, so your update was not posted.")
    if incident.is_closed:
        raise ValidationError("This incident is closed. Reopen it to add updates.")
    update = IncidentUpdate.objects.create(incident=incident, author=author, author_username=author.get_username(),
                                           kind=IncidentUpdate.Kind.COMMENT, message=message.strip())
    _touch(incident)
    log_action(actor=author, action=AuditAction.COMMENT, obj=incident, changes={"update": [None, "posted"]}, request=request)
    _emit(signals.incident_commented, incident=incident, actor=author, update=update)
    return update


# ------------------------------------------------------------------ ticket links
def find_ticket(actor, text):
    """Resolve a ticket number typed by the user among the tickets the actor may see."""
    number = " ".join((text or "").split()).upper()
    if not number:
        raise ValidationError("Enter a ticket number.")
    ticket = ticket_services.visible_tickets(actor).filter(number=number).first()
    if ticket is None:
        raise ValidationError(f"No ticket “{number}” was found among the tickets you can access.")
    return ticket


def _link(incident, ticket, actor):
    link = IncidentTicket.objects.create(incident=incident, ticket=ticket, linked_by=actor)
    record_change(incident, actor, "linked ticket", "", ticket.number)
    ticket_services.record_history(ticket, actor, "incident", "", f"Linked to {incident.number}")
    return link


@transaction.atomic
def link_ticket(*, incident, ticket, actor, request=None):
    lock_and_refresh(incident)
    if incident.is_closed:
        raise ValidationError("A closed incident cannot be changed. Reopen it first.")
    if not ticket_services.visible_tickets(actor).filter(pk=ticket.pk).exists():
        raise ValidationError("You cannot access this ticket.")
    if IncidentTicket.objects.filter(incident=incident, ticket=ticket).exists():
        raise ValidationError(f"{ticket.number} is already linked to {incident.number}.")
    _link(incident, ticket, actor)
    _touch(incident)
    log_action(actor=actor, action=AuditAction.UPDATE, obj=incident, changes={"linked_ticket": [None, ticket.number]}, request=request)


@transaction.atomic
def unlink_ticket(*, incident, ticket, actor, request=None):
    lock_and_refresh(incident)
    if incident.is_closed:
        raise ValidationError("A closed incident cannot be changed. Reopen it first.")
    deleted, _ = IncidentTicket.objects.filter(incident=incident, ticket=ticket).delete()
    if not deleted:
        raise ValidationError("This ticket is not linked to the incident.")
    record_change(incident, actor, "linked ticket", ticket.number, "unlinked")
    ticket_services.record_history(ticket, actor, "incident", f"Linked to {incident.number}", "Unlinked")
    _touch(incident)
    log_action(actor=actor, action=AuditAction.UPDATE, obj=incident, changes={"linked_ticket": [ticket.number, None]}, request=request)
