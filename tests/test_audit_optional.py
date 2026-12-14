"""Technical audit optional items (Dec 2026): DB-002 (ticket status/priority checked by the database), DB-003 (no
duplicate index on the audit actor) and ARCH-004 (large modules split, old import paths kept). Invented data only."""
import importlib
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.test import TestCase

from apps.audit_logs.models import AuditLog
from apps.tickets.models import Category, Ticket

User = get_user_model()


class TicketValueChecksTests(TestCase):
    """DB-002"""

    @classmethod
    def setUpTestData(cls):
        user = User.objects.create_user("rafi", email="rafi@example.test", password="Str0ng-Test-Pass!")
        cls.ticket = Ticket.objects.create(number="TKT-EX-0001", title="Example", description="Example.",
                                           category=Category.objects.create(name="Example category"), requester=user)

    def test_database_refuses_unknown_values(self):
        for field, value in (("status", "escalated"), ("priority", "urgent"), ("status", ""), ("priority", "")):
            with self.subTest(field=field, value=value), self.assertRaises(IntegrityError), transaction.atomic():
                Ticket.objects.filter(pk=self.ticket.pk).update(**{field: value})

    def test_every_known_value_is_accepted(self):
        for status in Ticket.Status.values:
            Ticket.objects.filter(pk=self.ticket.pk).update(status=status)
        for priority in Ticket.Priority.values:
            Ticket.objects.filter(pk=self.ticket.pk).update(priority=priority)

    def test_constraints_list_exactly_the_choices(self):
        """A new status or priority needs a migration that replaces the check (CLAUDE.md)."""
        checks = {c.name: dict(c.condition.children)[f"{c.name.split('_')[1]}__in"] for c in Ticket._meta.constraints
                  if c.name in ("ticket_status_valid", "ticket_priority_valid")}
        self.assertEqual(sorted(checks["ticket_status_valid"]), sorted(Ticket.Status.values))
        self.assertEqual(sorted(checks["ticket_priority_valid"]), sorted(Ticket.Priority.values))
        migration = importlib.import_module("apps.tickets.migrations.0009_status_priority_checks")
        self.assertEqual(sorted(migration.STATUSES), sorted(Ticket.Status.values))
        self.assertEqual(sorted(migration.PRIORITIES), sorted(Ticket.Priority.values))

    def test_migration_stops_with_a_clear_message_for_unknown_values(self):
        from django.apps import apps
        migration = importlib.import_module("apps.tickets.migrations.0009_status_priority_checks")
        migration.refuse_unknown_values(apps, None)  # clean data: nothing to report
        bad = [("TKT-EX-0002", "escalated", "medium")]
        fake = mock.Mock()
        fake.objects.exclude.return_value.values_list.return_value.__getitem__ = lambda self, s: bad
        with mock.patch.object(apps, "get_model", return_value=fake):
            with self.assertRaisesMessage(RuntimeError, "TKT-EX-0002 (status 'escalated', priority 'medium')"):
                migration.refuse_unknown_values(apps, None)


class AuditActorIndexTests(TestCase):
    """DB-003"""

    def test_actor_has_only_the_composite_index(self):
        with connection.cursor() as cursor:
            constraints = connection.introspection.get_constraints(cursor, AuditLog._meta.db_table)
        leading_actor = {name: c["columns"] for name, c in constraints.items() if c["index"] and c["columns"][:1] == ["actor_id"]}
        self.assertEqual(leading_actor, {"audit_actor_idx": ["actor_id", "created_at"]})
        self.assertFalse(AuditLog._meta.get_field("actor").db_index)

    def test_deleting_a_user_still_clears_the_actor(self):
        user = User.objects.create_user("gone", email="gone@example.test", password="Str0ng-Test-Pass!")
        entry = AuditLog.objects.create(actor=user, actor_username="gone", action="login")
        user.delete()
        entry = AuditLog.objects.get(pk=entry.pk)
        self.assertEqual((entry.actor_id, entry.actor_username), (None, "gone"))


class ModuleSplitTests(TestCase):
    """ARCH-004: the split modules still answer to their old names."""

    def test_old_import_paths(self):
        from apps.reports import base, services as reports
        from apps.tickets import access, bulk, services, views, views_attachments, views_categories
        for name in ("ReportResult", "ReportFilters", "Section", "Column", "base_tickets", "describe_filters", "can_see_sla",
                     "UNRESOLVED", "MAX_RANGE_DAYS", "default_range"):
            self.assertIs(getattr(reports, name), getattr(base, name), name)
        for name in ("visible_tickets", "visible_comments", "visible_history", "visible_attachments", "assignable_users",
                     "assignee_label", "sees_every_ticket", "GATED_HISTORY_FIELDS"):
            self.assertIs(getattr(services, name), getattr(access, name), name)
        for name in ("BULK_LIMIT", "BULK_STATUSES", "bulk_actions", "bulk_update"):
            self.assertIs(getattr(services, name), getattr(bulk, name), name)
        with self.assertRaises(AttributeError):
            services.no_such_name  # noqa: B018
        for name in ("attachment_download", "attachment_preview"):
            self.assertIs(getattr(views, name), getattr(views_attachments, name))
        for name in ("CategoryListView", "CategoryCreateView", "CategoryUpdateView", "category_toggle_active"):
            self.assertIs(getattr(views, name), getattr(views_categories, name))
        self.assertTrue(hasattr(services, "visible_users") and hasattr(views, "file_views"))

    def test_row_limits_still_patchable_where_tests_patch_them(self):
        from apps.reports import services as reports
        with mock.patch.object(reports, "MAX_ROWS", 1):
            self.assertEqual(reports._load(Ticket.objects.none()), ([], False))
        self.assertTrue(hasattr(reports, "PDF_MAX_ROWS") and hasattr(reports, "YEARS_BACK"))

    def test_modules_are_smaller(self):
        from pathlib import Path
        from django.conf import settings
        for path in ("apps/reports/services.py", "apps/tickets/services.py", "apps/tickets/views.py"):
            lines = Path(settings.BASE_DIR, path).read_text(encoding="utf-8").count("\n")
            self.assertLess(lines, 500, path)
