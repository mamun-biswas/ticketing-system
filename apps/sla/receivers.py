"""Keep ticket SLAs in step with ticket events. Best-effort: a failure is logged and never breaks the ticket action
(`check_sla` repairs drift). Each receiver loads the SLA fresh."""
from django.dispatch import receiver
from django.utils import timezone

from apps.common.signals import safe_handler
from apps.tickets import signals

from . import services
from .models import TicketSLA


def _sla(ticket):
    return TicketSLA.objects.select_related("policy__calendar", "ticket").filter(ticket=ticket).first()


@receiver(signals.ticket_created, dispatch_uid="sla_ticket_created")
@safe_handler
def on_created(sender, ticket, actor, **kwargs):
    services.attach_sla(ticket)


@receiver(signals.ticket_approved, dispatch_uid="sla_ticket_approved")
@safe_handler
def on_approved(sender, ticket, actor, **kwargs):
    # the clock starts when the organisation accepts the ticket, not while it waited for approval
    services.attach_sla(ticket, start=ticket.reviewed_at)


@receiver(signals.ticket_status_changed, dispatch_uid="sla_ticket_status")
@safe_handler
def on_status_changed(sender, ticket, actor, old_status, new_status, **kwargs):
    sla = _sla(ticket)
    if sla is None:
        return
    now = timezone.now()
    services.sync_state(sla, ticket, now)
    if new_status in services.PROGRESS_STATUSES and actor is not None and actor.pk != ticket.requester_id:
        sla.responded_at = sla.responded_at or now
        sla.save(update_fields=["responded_at", "updated_at"])
    services.refresh(sla, now)


@receiver(signals.ticket_commented, dispatch_uid="sla_ticket_comment")
@safe_handler
def on_comment(sender, ticket, actor, comment, **kwargs):
    if comment.is_internal or actor is None or actor.pk == ticket.requester_id:
        return
    sla = _sla(ticket)
    if sla is not None:
        services.mark_response(sla, timezone.now())


@receiver(signals.ticket_updated, dispatch_uid="sla_ticket_updated")
@safe_handler
def on_updated(sender, ticket, actor, changes, **kwargs):
    if "priority" not in changes:
        return
    sla = _sla(ticket)
    if sla is not None:
        services.reprioritize(sla, ticket, timezone.now())
