"""Signals sent by incident services (notifications and later modules listen; incidents imports none of them)."""
from django.dispatch import Signal

incident_declared = Signal()        # incident, actor
incident_assigned = Signal()        # incident, actor, old_owner, old_vendor
incident_status_changed = Signal()  # incident, actor, old_status, new_status
incident_commented = Signal()       # incident, actor, update
