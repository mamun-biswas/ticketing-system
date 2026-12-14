"""Signals sent by ticket services so other modules (notifications, later SLA/incidents) can react
without `tickets` importing them. Receivers must never break the ticket action (see notifications/receivers.py)."""
from django.dispatch import Signal

ticket_created = Signal()          # ticket, actor
ticket_assigned = Signal()         # ticket, actor, old_assignee, old_vendor
ticket_status_changed = Signal()   # ticket, actor, old_status, new_status
ticket_commented = Signal()        # ticket, actor, comment
ticket_updated = Signal()          # ticket, actor, changes (dict of field -> [old, new]) - details edited
ticket_submitted = Signal()        # ticket, actor - raised by a vendor user, waits for approval (no ticket_created yet)
ticket_approved = Signal()         # ticket, actor - approval given: the ticket now enters the normal queue (status New)
ticket_rejected = Signal()         # ticket, actor - not approved (status Rejected, final)
