"""Turn ticket events into notifications.

Rules: nobody is notified of their own action; a recipient must be able to see the ticket (so requesters and
vendor users never hear about tickets they cannot open); internal notes only go to staff who may read them;
comment text is never copied into a notification or email.
"""
import logging

from django.conf import settings
from django.contrib.auth import get_user_model
from django.dispatch import receiver
from django.urls import reverse

from apps.common.signals import safe_handler
from apps.incidents import services as incident_services
from apps.incidents import signals as incident_signals
from apps.knowledge_base import services as kb_services
from apps.knowledge_base import signals as kb_signals
from apps.tickets import services as ticket_services
from apps.tickets import signals
from apps.tickets.models import Ticket

from .models import EventType
from .services import notify, users_with_permission

logger = logging.getLogger(__name__)
User = get_user_model()


def _name(user):
    return user.display_name if user else "The system"


def _link(ticket):
    return reverse("tickets:ticket_detail", args=[ticket.pk])


def _can_see(user, ticket):
    return ticket_services.can_see_ticket(user, ticket)  # same rule as visible_tickets, without a query


def _participants(ticket):
    users = [ticket.requester]
    if ticket.assignee_id:
        users.append(ticket.assignee)
    if ticket.vendor_id:
        users.extend(User.objects.filter(vendor_id=ticket.vendor_id, is_active=True))
    return users


def _send(ticket, users, event_type, title, message, actor):
    # one permission query for all recipients instead of about four queries each (load test 15 Dec 2026)
    visible = ticket_services.users_who_can_see(users, ticket)
    return notify(recipients=visible, event_type=event_type, title=title, message=message,
                  link=_link(ticket), target=ticket, actor=actor)


def _holders_of(codename):
    return users_with_permission("tickets", codename)


def new_ticket_alert_recipients(ticket):
    """Who receives "New ticket" (docs/NEW_TICKET_NOTIFICATION_RECIPIENTS.md, approved 16 Dec 2026).

    Starts from every active internal holder of `assign_ticket` (today's rule) and narrows it to the category's
    handling departments: R1 switch off -> everyone; R3 not mapped -> everyone (D4); R4 assigners whose own department is
    mapped and who can see the ticket, or everyone if there is none (Q2) - the actor counts as eligible, so when only the
    actor qualifies nobody else is told (U1); R5 a ticket's assignee is added (never set at creation today). The
    usual rules still apply afterwards in `_send`/`notify`: visibility, actor and inactive users skipped, preferences,
    one notification per person."""
    assigners = list(_holders_of("assign_ticket"))
    recipients = assigners
    if getattr(settings, "NEW_TICKET_ALERTS_BY_DEPARTMENT", True):
        departments = ticket_services.handling_departments(ticket)
        if departments:
            selected = ticket_services.users_who_can_see([u for u in assigners if u.department_id in departments], ticket)
            recipients = selected or assigners
    if ticket.assignee_id:
        recipients = recipients + [ticket.assignee]
    return recipients


@receiver(signals.ticket_created, dispatch_uid="notify_ticket_created")
@safe_handler
def on_ticket_created(sender, ticket, actor, **kwargs):
    _send(ticket, new_ticket_alert_recipients(ticket), EventType.TICKET_CREATED, f"New ticket {ticket.number}",
          f"{_name(ticket.requester)} raised “{ticket.title}” ({ticket.get_priority_display()} priority). It needs assignment.", actor)
    if actor is not None and ticket.requester_id != actor.pk:
        _send(ticket, [ticket.requester], EventType.TICKET_CREATED, f"Ticket {ticket.number} raised for you",
              f"{_name(actor)} raised “{ticket.title}” on your behalf.", actor)


@receiver(signals.ticket_submitted, dispatch_uid="notify_ticket_submitted")
@safe_handler
def on_ticket_submitted(sender, ticket, actor, **kwargs):
    vendor = ticket.vendor.name if ticket.vendor_id else "a vendor"
    _send(ticket, _holders_of("approve_ticket"), EventType.TICKET_APPROVAL, f"{ticket.number} awaits approval",
          f"{_name(actor)} ({vendor}) raised “{ticket.title}”. Approve or reject it.", actor)


@receiver(signals.ticket_approved, dispatch_uid="notify_ticket_approved")
@safe_handler
def on_ticket_approved(sender, ticket, actor, **kwargs):
    _send(ticket, [ticket.requester], EventType.TICKET_APPROVED, f"{ticket.number} was approved",
          f"{_name(actor)} approved “{ticket.title}”. Work on it can start.", actor)
    # from now on it is a normal new ticket: tell the people who assign tickets (same alert and rule as a new ticket, Q3)
    _send(ticket, new_ticket_alert_recipients(ticket), EventType.TICKET_CREATED, f"New ticket {ticket.number}",
          f"“{ticket.title}” from {ticket.vendor.name if ticket.vendor_id else 'a vendor'} was approved "
          f"({ticket.get_priority_display()} priority). It needs assignment.", actor)


@receiver(signals.ticket_rejected, dispatch_uid="notify_ticket_rejected")
@safe_handler
def on_ticket_rejected(sender, ticket, actor, **kwargs):
    _send(ticket, [ticket.requester], EventType.TICKET_REJECTED, f"{ticket.number} was not approved",
          f"{_name(actor)} did not approve “{ticket.title}”. The reason is on the ticket.", actor)


@receiver(signals.ticket_assigned, dispatch_uid="notify_ticket_assigned")
@safe_handler
def on_ticket_assigned(sender, ticket, actor, old_assignee, old_vendor, **kwargs):
    new_assignee, vendor = ticket.assignee, ticket.vendor
    if new_assignee and new_assignee != old_assignee:
        _send(ticket, [new_assignee], EventType.TICKET_ASSIGNED, f"{ticket.number} assigned to you",
              f"{_name(actor)} assigned you “{ticket.title}”.", actor)
        if ticket.requester_id != new_assignee.pk:
            _send(ticket, [ticket.requester], EventType.TICKET_ASSIGNED, f"{ticket.number} now has an assignee",
                  f"Your ticket “{ticket.title}” is being handled by {_name(new_assignee)}.", actor)
    if old_assignee and old_assignee != new_assignee:
        _send(ticket, [old_assignee], EventType.TICKET_UNASSIGNED, f"{ticket.number} is no longer assigned to you",
              f"{_name(actor)} changed the assignee of “{ticket.title}”.", actor)
    if vendor and vendor != old_vendor:
        users = User.objects.filter(vendor=vendor, is_active=True)
        _send(ticket, users, EventType.TICKET_ASSIGNED, f"{ticket.number} assigned to {vendor.name}",
              f"{_name(actor)} assigned “{ticket.title}” to {vendor.name}.", actor)


@receiver(signals.ticket_status_changed, dispatch_uid="notify_ticket_status")
@safe_handler
def on_status_changed(sender, ticket, actor, old_status, new_status, **kwargs):
    old, new = Ticket.Status(old_status).label, Ticket.Status(new_status).label
    event = EventType.TICKET_REOPENED if new_status == Ticket.Status.REOPENED else EventType.TICKET_STATUS
    _send(ticket, _participants(ticket), event, f"{ticket.number}: {new.lower()}",
          f"{_name(actor)} changed the status of “{ticket.title}” from {old.lower()} to {new.lower()}.", actor)


@receiver(signals.ticket_commented, dispatch_uid="notify_ticket_comment")
@safe_handler
def on_comment(sender, ticket, actor, comment, **kwargs):
    if comment.is_internal:  # internal notes: only the assignee, and only if allowed to read internal notes
        assignee = ticket.assignee
        if assignee and assignee.has_perm("tickets.view_internal_note"):
            _send(ticket, [assignee], EventType.TICKET_COMMENT, f"{ticket.number}: internal note added",
                  f"{_name(actor)} added an internal note to “{ticket.title}”.", actor)
        return
    people = _participants(ticket)
    if ticket.status == Ticket.Status.APPROVAL:  # while waiting, questions/answers must reach the approvers too
        people += list(_holders_of("approve_ticket"))
    _send(ticket, people, EventType.TICKET_COMMENT, f"{ticket.number}: new comment",
          f"{_name(actor)} commented on “{ticket.title}”.", actor)


# ------------------------------------------------------------------ incidents
def _incident_link(incident):
    return reverse("incidents:incident_detail", args=[incident.pk])


def _send_incident(incident, users, event_type, title, message, actor):
    visible = [u for u in users if u is not None and incident_services.can_view(u, incident)]
    return notify(recipients=visible, event_type=event_type, title=title, message=message,
                  link=_incident_link(incident), target=incident, actor=actor)


def _incident_participants(incident):
    """Owner and reporter; for SEV1/SEV2 also everyone who can assign incidents (the incident managers)."""
    users = [incident.owner, incident.reported_by]
    if incident.severity in incident_services.MAJOR_SEVERITIES:
        users.extend(users_with_permission("incidents", "assign_incident"))
    return users


def _tell_vendor_of_incident(incident, actor):
    """A vendor's incident is new to it: every user of the vendor who may open it (like tickets; owner request Dec 2026)."""
    notify(recipients=incident_services.vendor_viewers(incident), event_type=EventType.INCIDENT_ASSIGNED,
           title=f"{incident.number} assigned to {incident.vendor.name}",
           message=f"{_name(actor)} assigned “{incident.title}” to {incident.vendor.name}.",
           link=_incident_link(incident), target=incident, actor=actor)


@receiver(incident_signals.incident_declared, dispatch_uid="notify_incident_declared")
@safe_handler
def on_incident_declared(sender, incident, actor, **kwargs):
    users = list(users_with_permission("incidents", "assign_incident"))
    if incident.severity in incident_services.MAJOR_SEVERITIES:  # major incidents alert every responder
        users.extend(users_with_permission("incidents", "change_incident"))
    users.append(incident.owner)
    where = f" ({incident.affected_service})" if incident.affected_service else ""
    _send_incident(incident, users, EventType.INCIDENT_DECLARED,
                   f"New {incident.get_severity_display().split(' - ')[0]} incident {incident.number}",
                   f"{_name(actor)} declared “{incident.title}”{where} - {incident.get_severity_display()}.", actor)
    if incident.vendor_id:
        _tell_vendor_of_incident(incident, actor)


@receiver(incident_signals.incident_assigned, dispatch_uid="notify_incident_assigned")
@safe_handler
def on_incident_assigned(sender, incident, actor, old_owner, old_vendor, **kwargs):
    if incident.owner and incident.owner != old_owner:
        _send_incident(incident, [incident.owner], EventType.INCIDENT_ASSIGNED, f"{incident.number} assigned to you",
                       f"{_name(actor)} made you the owner of “{incident.title}”.", actor)
    if old_owner and old_owner != incident.owner:
        _send_incident(incident, [old_owner], EventType.INCIDENT_ASSIGNED, f"{incident.number} is no longer yours",
                       f"{_name(actor)} changed the owner of “{incident.title}”.", actor)
    if incident.vendor and incident.vendor != old_vendor:
        _tell_vendor_of_incident(incident, actor)


@receiver(incident_signals.incident_status_changed, dispatch_uid="notify_incident_status")
@safe_handler
def on_incident_status(sender, incident, actor, old_status, new_status, **kwargs):
    old, new = incident.Status(old_status).label, incident.Status(new_status).label
    _send_incident(incident, _incident_participants(incident), EventType.INCIDENT_STATUS, f"{incident.number}: {new.lower()}",
                   f"{_name(actor)} changed “{incident.title}” from {old.lower()} to {new.lower()}.", actor)
    reopened = new_status == incident.Status.INVESTIGATING and old_status in (incident.Status.RESOLVED, incident.Status.CLOSED)
    if new_status == incident.Status.RESOLVED or reopened:  # tell the people working the linked tickets
        word = "resolved" if new_status == incident.Status.RESOLVED else "reopened"
        for ticket in incident.tickets.select_related("assignee"):
            if ticket.assignee and _can_see(ticket.assignee, ticket):
                notify(recipients=[ticket.assignee], event_type=EventType.INCIDENT_STATUS, actor=actor, target=ticket,
                       title=f"Incident {incident.number} {word} (linked to {ticket.number})",
                       message=f"The incident “{incident.title}” linked to your ticket was {word}.", link=_link(ticket))


@receiver(incident_signals.incident_commented, dispatch_uid="notify_incident_comment")
@safe_handler
def on_incident_comment(sender, incident, actor, update, **kwargs):
    """Owner and reporter; an update by organisation staff also reaches the users of the incident's vendor."""
    people = [u for u in (incident.owner, incident.reported_by) if u is not None and incident_services.can_view(u, incident)]
    if not getattr(actor, "vendor_id", None):
        people.extend(incident_services.vendor_viewers(incident))
    notify(recipients=people, event_type=EventType.INCIDENT_UPDATE, title=f"{incident.number}: new update",
           message=f"{_name(actor)} posted an update on “{incident.title}”.", link=_incident_link(incident),
           target=incident, actor=actor)


# ------------------------------------------------------------------ knowledge base
def _send_article(article, users, event_type, title, message, actor):
    visible = [u for u in users if u is not None and kb_services.visible_articles(u).filter(pk=article.pk).exists()]
    return notify(recipients=visible, event_type=event_type, title=title, message=message,
                  link=reverse("kb:article_detail", args=[article.pk]), target=article, actor=actor)


@receiver(kb_signals.article_submitted, dispatch_uid="notify_kb_submitted")
@safe_handler
def on_article_submitted(sender, article, actor, **kwargs):
    _send_article(article, users_with_permission("knowledge_base", "publish_kbarticle"), EventType.KB_REVIEW,
                  "Article waiting for review", f"{_name(actor)} submitted “{article.title}” for review.", actor)


@receiver(kb_signals.article_published, dispatch_uid="notify_kb_published")
@safe_handler
def on_article_published(sender, article, actor, **kwargs):
    _send_article(article, [article.author], EventType.KB_PUBLISHED, "Your article was published",
                  f"{_name(actor)} published “{article.title}”.", actor)


@receiver(kb_signals.article_returned, dispatch_uid="notify_kb_returned")
@safe_handler
def on_article_returned(sender, article, actor, **kwargs):
    _send_article(article, [article.author], EventType.KB_RETURNED, "Your article was sent back",
                  f"{_name(actor)} returned “{article.title}” to draft. Open it to see the note.", actor)
