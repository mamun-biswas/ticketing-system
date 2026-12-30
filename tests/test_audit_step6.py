"""Re-audit step 6 (Dec 2026): QUERY-007 vendor "Needs your action" without growing id lists, CODE-003 vendor document
download through the shared helper. Invented data only."""
import shutil
import sqlite3
import tempfile
import unittest
from unittest import mock

from django.db import OperationalError, connection
from django.db.models import Q
from django.test import override_settings
from django.utils import timezone

from apps.dashboard import services
from apps.sla import services as sla_services
from apps.sla.models import TicketSLA
from apps.tickets import services as ts
from apps.tickets.models import Ticket
from tests.test_dashboard_needs_action import Base

COUNT = 30
LIMIT = 15  # SQLite parameters per query in the limited test: the new card needs 13 whatever the number of tickets,
#            the previous one needed one per ticket (20 here)


def previous_vendor_card(user, qs, now):
    """The vendor part of `action_items` before QUERY-007 (id lists), reduced to comparable values."""
    qs = services._with_last_reply(qs)
    unresolved = qs.filter(status__in=services.UNRESOLVED)
    waiting = unresolved.filter(Q(last_reply_vendor__isnull=True) | ~Q(last_reply_vendor=user.vendor_id),
                                last_reply_author__isnull=False)
    waiting_ids = list(waiting.values_list("pk", flat=True))
    rest = list(unresolved.exclude(pk__in=waiting_ids).order_by("updated_at"))
    states = {}
    if user.has_perm("sla.view_ticketsla"):
        states = {s.ticket_id: sla_services.quick_state(s, now)
                  for s in TicketSLA.objects.filter(ticket__in=rest).prefetch_related("pauses")}
    rest.sort(key=lambda t: (services.SLA_URGENCY.get(states.get(t.pk), 2), t.updated_at))
    return (len(waiting_ids), [t.pk for t in waiting.order_by("last_reply_at")[:services.ACTION_LIMIT]],
            len(rest), [(t.pk, states.get(t.pk, "")) for t in rest[:services.ACTION_LIMIT]])


def comparable(card):
    reply, open_ = card["groups"]
    return (reply["total"], [r["ticket"].pk for r in reply["rows"]],
            open_["total"], [(r["ticket"].pk, r["state"]) for r in open_["rows"]])


class VendorWorld(Base):
    def setUp(self):
        super().setUp()
        for i in range(COUNT):
            ticket = self.ticket(f"Example fault {i}")
            ts.assign_ticket(ticket=ticket, actor=self.manager, assignee=self.vuser, vendor=self.vendor)
            if i % 3 == 0:  # the team asked last: waiting for the vendor
                ts.add_comment(ticket=Ticket.objects.get(pk=ticket.pk), author=self.support, body="Any news?")
            elif i % 3 == 1:  # the vendor answered last
                ts.add_comment(ticket=Ticket.objects.get(pk=ticket.pk), author=self.vcolleague, body="Working on it.")
        # some SLA states differ so the urgency order matters
        TicketSLA.objects.filter(ticket__title__in=["Example fault 2", "Example fault 5"]).update(resolution_breached=True)

    def card_values(self):
        qs = ts.visible_tickets(self.vuser)
        return comparable(services.action_items(self.vuser, qs, timezone.now()))


class VendorCardTests(VendorWorld):
    def test_same_card_as_the_previous_method(self):
        now = timezone.now()
        qs = ts.visible_tickets(self.vuser)
        self.assertEqual(comparable(services.action_items(self.vuser, qs, now)), previous_vendor_card(self.vuser, qs, now))
        self.assertEqual(self.card_values()[0], 10)

    @unittest.skipUnless(connection.vendor == "sqlite" and hasattr(sqlite3.Connection, "setlimit"),
                         "needs SQLite and Python 3.11+ (sqlite3 setlimit)")
    def test_works_when_the_vendor_has_more_tickets_than_sqlite_allows_parameters(self):
        connection.ensure_connection()
        raw = connection.connection
        old = raw.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
        raw.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, LIMIT)
        self.addCleanup(raw.setlimit, sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, old)
        with self.assertRaises(OperationalError):  # the previous method fails here
            previous_vendor_card(self.vuser, ts.visible_tickets(self.vuser), timezone.now())
        waiting, _, rest, rows = self.card_values()
        self.assertEqual((waiting, rest), (10, 20))
        self.assertEqual(len(rows), services.ACTION_LIMIT)
        self.client.force_login(self.vuser)
        self.assertEqual(self.client.get("/").status_code, 200)


class VendorDocumentDownloadTests(Base):
    def test_download_uses_the_shared_helper(self):
        from django.core.files.base import ContentFile
        from django.http import HttpResponse

        from apps.vendors.models import VendorDocument
        from tests.test_dashboard_needs_action import make_user

        vm = make_user("vina", "Vendor Manager")
        media = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, media, True)
        override = override_settings(MEDIA_ROOT=media)
        override.enable()
        self.addCleanup(override.disable)
        doc = VendorDocument(vendor=self.vendor, title="Example agreement", original_name="agreement.pdf",
                             content_type="application/pdf", size=16, uploaded_by=vm)
        doc.file.save("agreement.pdf", ContentFile(b"%PDF-1.4 example"), save=False)
        doc.save()
        self.client.force_login(vm)
        with mock.patch("apps.common.file_views.download_response", return_value=HttpResponse("example")) as helper:
            response = self.client.get(f"/vendors/documents/{doc.pk}/download/")
        self.assertEqual(response.status_code, 200)
        helper.assert_called_once()
        self.assertEqual(helper.call_args.args[1], "agreement.pdf")
