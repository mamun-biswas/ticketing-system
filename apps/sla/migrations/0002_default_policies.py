"""Starter SLA configuration - generic, editable under Service levels. Adjust it to your organisation.

* Calendar "Standard office hours": Sunday-Thursday 09:00-17:00 (holidays are added by you).
* Policies: Critical runs 24x7, the others count office hours.
* Escalation: resolution warns the assignee (and the vendor) at 75%, escalates to managers when breached and again at 150%;
  a missed first response alerts the assignee and managers.
"""
from datetime import time

from django.db import migrations

CALENDAR = {"name": "Standard office hours", "working_days": "6,0,1,2,3", "start_time": time(9, 0), "end_time": time(17, 0),
            "description": "Sunday to Thursday, 09:00-17:00 (add public holidays under Business calendars)."}

# name, priority, response min, resolution min, uses calendar
POLICIES = [
    ("Critical - 24x7", "critical", 30, 240, False),
    ("High", "high", 120, 480, True),
    ("Medium", "medium", 240, 1440, True),
    ("Low", "low", 480, 2400, True),
]

# metric, level, percent, assignee, managers, vendor
RULES = [
    ("resolution", 1, 75, True, False, True),
    ("resolution", 2, 100, True, True, True),
    ("resolution", 3, 150, False, True, False),
    ("response", 1, 100, True, True, False),
]


def seed(apps, schema_editor):
    Calendar = apps.get_model("sla", "SLACalendar")
    Policy = apps.get_model("sla", "SLAPolicy")
    Rule = apps.get_model("sla", "EscalationRule")
    calendar, _ = Calendar.objects.get_or_create(name=CALENDAR["name"], defaults=CALENDAR)
    for name, priority, response, resolution, business in POLICIES:
        policy, _ = Policy.objects.get_or_create(name=name, defaults=dict(
            priority=priority, response_minutes=response, resolution_minutes=resolution,
            calendar=calendar if business else None, pause_while_pending=True, is_active=True,
            description="Starter policy - edit to match your agreements."))
        for metric, level, percent, assignee, managers, vendor in RULES:
            Rule.objects.get_or_create(policy=policy, metric=metric, level=level, defaults=dict(
                at_percent=percent, notify_assignee=assignee, notify_managers=managers, notify_vendor=vendor))


def unseed(apps, schema_editor):
    apps.get_model("sla", "SLAPolicy").objects.filter(name__in=[p[0] for p in POLICIES], ticket_slas__isnull=True).delete()
    apps.get_model("sla", "SLACalendar").objects.filter(name=CALENDAR["name"], policies__isnull=True).delete()


class Migration(migrations.Migration):
    dependencies = [("sla", "0001_initial")]
    operations = [migrations.RunPython(seed, unseed)]
