"""Reports (Phase 9). Reports are computed from existing data; this module stores nothing.

`Report` is an unmanaged, table-less model that only carries the report permissions
(so they can be granted to roles like any other Django permission).
"""
from django.db import models


class Report(models.Model):
    class Meta:
        managed = False
        default_permissions = ()
        permissions = [
            ("view_ticket_reports", "Can view ticket, monthly/yearly, employee and department reports"),
            ("view_vendor_reports", "Can view vendor performance reports"),
            ("view_sla_reports", "Can view SLA compliance reports"),
            ("export_reports", "Can export reports to Excel and PDF"),
        ]
