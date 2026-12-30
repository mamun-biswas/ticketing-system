"""Many running SLAs (technical audit QUERY-005, Dec 2026).

Above about 32,700 running SLAs, `prefetch_related("pauses")` sent more than SQLite's 32,766 query parameters: staff
dashboards and the SLA overview answered 500 and `run_check` stopped. Pauses are now read with a sub-query
(`sla.services.with_pauses`). These tests lower SQLite's parameter limit for one connection so the same failure can be
shown with a few dozen SLAs. Invented data only.
"""
import sqlite3
import unittest
from datetime import timedelta

from django.db import OperationalError, connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.sla import services as sla
from apps.sla.models import TicketSLA, TicketSLAPause
from tests.test_volume import make_user, seed

RUNNING = 70
LIMIT = 50  # parameters per query for the limited tests; fewer than RUNNING


def can_lower_limit():
    return connection.vendor == "sqlite" and hasattr(sqlite3.Connection, "setlimit")


class WithPausesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = make_user("ada", "System Administrator")
        cls.requester = make_user("rafi", "Requester")
        seed(RUNNING, cls.requester)
        now = timezone.now()
        slas = list(TicketSLA.objects.order_by("pk"))
        for i, item in enumerate(slas[:10]):  # two closed pauses each, stored newest first to check the ordering
            for hours in (5, 20):
                TicketSLAPause.objects.create(sla=item, reason=TicketSLAPause.Reason.PENDING, started_at=now - timedelta(hours=hours + i),
                                              ended_at=now - timedelta(hours=hours + i - 1))

    def test_same_pauses_as_prefetch_in_time_order(self):
        qs = TicketSLA.objects.filter(resolution_met_at__isnull=True)
        rows = sla.with_pauses(qs)
        expected = {s.pk: [p.pk for p in s.pauses.all()] for s in qs.prefetch_related("pauses")}
        self.assertEqual(len(rows), RUNNING)
        self.assertEqual({row.pk: [p.pk for p in row.pause_list] for row in rows}, expected)
        self.assertEqual(sum(len(row.pause_list) for row in rows), 20)

    def test_two_queries_whatever_the_number_of_rows(self):
        with CaptureQueriesContext(connection) as ctx:
            sla.with_pauses(TicketSLA.objects.all())
        self.assertEqual(len(ctx), 2)

    def test_overview_and_run_check_unchanged_results(self):
        """Figures equal a fresh per-SLA evaluation (the pre-change method) for every running SLA."""
        now = timezone.now()
        result = sla.overview(self.admin, now=now, limit=1000)
        expected = {}
        for item in TicketSLA.objects.filter(resolution_met_at__isnull=True):
            state = sla.evaluate(item, now).worst_open_state
            expected[state] = expected.get(state, 0) + 1
        self.assertEqual(result["counts"], expected)
        self.assertEqual(result["total"], RUNNING)
        self.assertEqual(sla.run_check(now)["checked"], RUNNING)


@unittest.skipUnless(can_lower_limit(), "needs SQLite and Python 3.11+ (sqlite3 setlimit)")
class ParameterLimitTests(TestCase):
    """With SQLite allowing only LIMIT parameters per query and RUNNING (> LIMIT) running SLAs."""

    @classmethod
    def setUpTestData(cls):
        cls.admin = make_user("ada", "System Administrator")
        cls.requester = make_user("rafi", "Requester")
        seed(RUNNING, cls.requester)

    def setUp(self):
        sla.clear_figures_cache()
        connection.ensure_connection()
        raw = connection.connection
        old = raw.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
        raw.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, LIMIT)
        self.addCleanup(raw.setlimit, sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, old)
        self.client.force_login(self.admin)

    def test_limit_is_active_for_the_old_prefetch(self):
        with self.assertRaises(OperationalError):
            ids = list(TicketSLA.objects.values_list("pk", flat=True))
            list(TicketSLAPause.objects.filter(sla__in=ids).order_by("-id"))  # a statement not prepared before

    def test_overview_and_dashboard_and_sla_page(self):
        self.assertEqual(sla.overview(self.admin)["total"], RUNNING)
        sla.clear_figures_cache()
        self.assertEqual(self.client.get("/").status_code, 200)
        self.assertEqual(self.client.get(reverse("sla:overview")).status_code, 200)

    def test_run_check(self):
        result = sla.run_check()
        self.assertEqual((result["checked"], result["errors"]), (RUNNING, 0))
