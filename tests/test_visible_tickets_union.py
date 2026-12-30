"""Own-ticket visibility as a UNION of indexed look-ups (technical audit QUERY-006, Dec 2026).

People who cannot see every ticket see the tickets they requested, created or are assigned to. The filter used to be
`requester OR created_by OR assignee`, which SQLite answers by reading the whole ticket table; it is now
`pk IN (… UNION … UNION …)`. These tests prove the rows are the same in every combination used by the pages, and that
SQLite no longer scans the table. Invented data only.
"""
from django.db import connection
from django.db.models import Count, Q

from apps.tickets import services as tservices
from apps.tickets.models import Ticket
from tests.test_phase6 import World, dt, make_user, new_ticket


def previous_rule(user):
    """`visible_tickets` for non-see-all users before QUERY-006, as the reference."""
    return Ticket.objects.filter(Q(requester=user) | Q(created_by=user) | Q(assignee=user))


class VisibilityWorld(World):
    """Tickets where the two requesters are requester, creator and/or assignee in every combination."""

    def setUp(self):
        super().setUp()
        self.req2 = make_user("req2", "Requester")
        r1, r2 = self.req, self.req2
        plans = [(r1, r1, None, None), (r1, r1, r1, None), (r1, self.sup, r2, None),  # (requester, creator, assignee)
                 (self.tm, r1, None, None), (self.tm, r2, r1, None), (self.sup, self.sup, self.v1, self.acme),
                 (r2, r2, self.sup, None), (self.tm, self.tm, self.v2, self.other)]
        for i, (requester, creator, assignee, vendor) in enumerate(plans * 2):
            ticket = new_ticket(requester, dt(3, 10), title=f"Example fault {i}",
                                priority=["low", "medium", "high", "critical"][i % 4])
            Ticket.objects.filter(pk=ticket.pk).update(created_by=creator, assignee=assignee, vendor=vendor)
        self.limited = [r1, r2, self.v1, self.v2]


class SameRowsTests(VisibilityWorld):
    def test_same_rows_for_every_person(self):
        self.assertFalse(tservices.sees_every_ticket(self.req))
        for user in self.limited + [self.tm, self.adm, self.sup]:
            with self.subTest(user=user.username):
                got = list(tservices.visible_tickets(user).values_list("pk", flat=True))
                self.assertEqual(len(got), len(set(got)))  # no duplicates
                if user.vendor_id or tservices.sees_every_ticket(user):
                    continue  # unchanged branches
                self.assertEqual(set(got), set(previous_rule(user).values_list("pk", flat=True)))
                self.assertTrue(got)

    def test_same_results_when_combined_like_the_pages_do(self):
        user = self.req
        self.assertFalse(tservices.sees_every_ticket(user))
        new, old = tservices.visible_tickets(user), previous_rule(user)
        open_ = [Ticket.Status.NEW, Ticket.Status.IN_PROGRESS, Ticket.Status.PENDING]
        combos = {
            "count": lambda qs: qs.count(),
            "status filter": lambda qs: sorted(qs.filter(status__in=open_).values_list("pk", flat=True)),
            "exclude": lambda qs: sorted(qs.exclude(priority="low").values_list("pk", flat=True)),
            "priority counts": lambda qs: sorted(qs.values("priority").annotate(n=Count("id")).order_by()
                                                 .values_list("priority", "n")),
            "newest first, page": lambda qs: list(qs.order_by("-created_at", "-id").values_list("pk", flat=True)[:5]),
            "by priority, page 2": lambda qs: list(qs.order_by("-priority", "-id").values_list("pk", flat=True)[3:6]),
            "exists for one": lambda qs: [qs.filter(pk=t.pk).exists() for t in Ticket.objects.order_by("pk")],
            "search": lambda qs: sorted(qs.filter(title__icontains="fault 1").values_list("pk", flat=True)),
            "or with another set": lambda qs: sorted((qs | Ticket.objects.filter(priority="critical"))
                                                     .values_list("pk", flat=True).distinct()),
        }
        for name, run in combos.items():
            with self.subTest(name):
                self.assertEqual(run(new), run(old))

    def test_ticket_pages_show_the_same_tickets(self):
        self.client.force_login(self.req)
        response = self.client.get("/tickets/")
        self.assertEqual(response.status_code, 200)
        for ticket in Ticket.objects.all():
            visible = previous_rule(self.req).filter(pk=ticket.pk).exists()
            self.assertEqual(self.client.get(f"/tickets/{ticket.pk}/").status_code, 200 if visible else 404, ticket.title)
        self.assertEqual(self.client.get("/").status_code, 200)


# sqlite_stat1 rows for tickets_ticket as ANALYZE wrote them on the audit's 100,037-ticket copy (invented data). With
# such statistics SQLite chose to read the whole table for the OR; without statistics it used the indexes.
LARGE_STATS = {
    "ticket_created_idx": "100037 1", "ticket_vendor_status_idx": "100037 972 146",
    "ticket_assignee_status_idx": "100037 220 41", "ticket_priority_idx": "100037 25010",
    "ticket_status_idx": "100037 12505", "tickets_ticket_requester_id_2072a2f2": "100037 20",
    "tickets_ticket_created_by_id_c418a145": "100037 16673", "tickets_ticket_assignee_id_3a5aa407": "100037 220",
    "tickets_ticket_vendor_id_99ccaa63": "100037 972",
}


class PlanTests(VisibilityWorld):
    def plan(self, qs):
        sql, params = qs.query.sql_with_params()
        with connection.cursor() as cursor:
            cursor.execute("EXPLAIN QUERY PLAN " + sql, params)
            return [row[3] for row in cursor.fetchall()]

    def load_large_statistics(self):
        self.addCleanup(self.drop_statistics)
        with connection.cursor() as cursor:
            cursor.execute("ANALYZE")
            cursor.execute("DELETE FROM sqlite_stat1 WHERE tbl = 'tickets_ticket'")
            for index, stat in LARGE_STATS.items():
                cursor.execute("INSERT INTO sqlite_stat1 (tbl, idx, stat) VALUES ('tickets_ticket', %s, %s)", [index, stat])
            cursor.execute("ANALYZE sqlite_schema")  # reload the statistics into the planner

    def drop_statistics(self):  # other tests keep planning without statistics
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM sqlite_stat1")
            cursor.execute("ANALYZE sqlite_schema")

    def test_sqlite_uses_the_indexes_with_and_without_statistics(self):
        if connection.vendor != "sqlite":
            self.skipTest("SQLite query plan")
        queries = {"priority counts": lambda: tservices.visible_tickets(self.req).values("priority")
                   .annotate(n=Count("id")).order_by(),
                   "newest 25": lambda: tservices.visible_tickets(self.req).order_by("-created_at")[:25]}
        for stats in ("none", "large"):
            if stats == "large":
                self.load_large_statistics()
                old = self.plan(previous_rule(self.req).order_by("-created_at")[:25])
                self.assertTrue([s for s in old if s.startswith("SCAN tickets_ticket")], old)  # the problem is reproduced
            for name, query in queries.items():
                with self.subTest(stats=stats, query=name):
                    plan = self.plan(query())
                    self.assertFalse([s for s in plan if s.startswith("SCAN tickets_ticket")], plan)
