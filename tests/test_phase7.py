"""Phase 7 - Incident management."""
from contextlib import contextmanager
from datetime import timedelta
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import ProtectedError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.audit_logs.models import AuditLog, ImmutableRecordError
from apps.incidents import services
from apps.incidents.models import Incident, IncidentCounter, IncidentTicket, IncidentUpdate
from apps.incidents.templatetags import incident_tags
from apps.notifications.models import Notification, NotificationPreference
from apps.tickets import services as tservices
from apps.tickets.models import Category, Ticket, TicketHistory
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"
S = Incident.Status
TS = Ticket.Status


@contextmanager
def at(when):
    with mock.patch("django.utils.timezone.now", return_value=when):
        yield


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


def new_ticket(requester, title="Posting fails", **kw):
    return tservices.create_ticket(actor=requester, requester=requester, title=title, description="Details",
                                   category=Category.objects.get(name="Software issue", parent__isnull=True), **kw)


class World(TestCase):
    def setUp(self):
        self.acme = Vendor.objects.create(name="Acme Software", status="active")
        self.tm, self.adm = make_user("tm", "Ticket Manager"), make_user("adm", "System Administrator")
        self.sup, self.sup2 = make_user("sup", "Support Staff"), make_user("sup2", "Support Staff")
        self.req, self.aud = make_user("req", "Requester"), make_user("aud", "Auditor")
        self.vm, self.v1 = make_user("vm", "Vendor Manager"), make_user("v1", "Vendor User", vendor=self.acme)
        Notification.objects.all().delete()

    def declare(self, actor=None, **kw):
        kw.setdefault("title", "ERP posting down")
        kw.setdefault("description", "Nobody can post vouchers")
        kw.setdefault("severity", "sev2")
        return services.declare_incident(actor=actor or self.sup, **kw)

    def notes(self, user, **kw):
        return Notification.objects.filter(recipient=user, **kw)

    def who_got(self, **kw):
        return {u.username for u in User.objects.all() if self.notes(u, **kw).exists()}

    def login(self, name):
        self.client.login(username=name, password=PW)


# ===================================================================== models
class ModelTests(World):
    def test_numbers_are_sequential_and_restart_each_year(self):
        base = timezone.localdate()  # read before patching
        with mock.patch("apps.incidents.services.timezone.localdate") as today:
            today.return_value = base.replace(year=2030, month=5, day=1)
            a, b = self.declare(), self.declare()
            today.return_value = base.replace(year=2031, month=5, day=1)
            c = self.declare()
        self.assertEqual((a.number, b.number, c.number), ("INC-2030-000001", "INC-2030-000002", "INC-2031-000001"))
        self.assertEqual(IncidentCounter.objects.get(year=2030).last_number, 2)
        self.assertFalse(Incident._meta.get_field("number").editable)

    def test_a_ticket_can_be_linked_to_an_incident_only_once(self):
        i, t = self.declare(), new_ticket(self.req)
        IncidentTicket.objects.create(incident=i, ticket=t)
        with self.assertRaises(IntegrityError), transaction.atomic():
            IncidentTicket.objects.create(incident=i, ticket=t)
        self.assertEqual(self.declare().tickets.count(), 0)

    def test_incidents_and_linked_tickets_are_protected(self):
        i, t = self.declare(), new_ticket(self.req)
        IncidentTicket.objects.create(incident=i, ticket=t)
        with self.assertRaises(ProtectedError):
            i.delete()
        with self.assertRaises(ProtectedError):
            t.delete()

    def test_timeline_is_append_only(self):
        i = self.declare()
        row = i.updates.first()
        row.message = "changed"
        with self.assertRaises(ImmutableRecordError):
            row.save()
        with self.assertRaises(ImmutableRecordError):
            row.delete()
        with self.assertRaises(ImmutableRecordError):
            IncidentUpdate.objects.all().update(message="x")
        with self.assertRaises(ImmutableRecordError):
            IncidentUpdate.objects.all().delete()

    def test_duration(self):
        now = timezone.now()
        i = self.declare(started_at=now - timedelta(hours=3))
        self.assertAlmostEqual(i.duration.total_seconds(), 3 * 3600, delta=5)
        Incident.objects.filter(pk=i.pk).update(status=S.RESOLVED, resolved_at=now - timedelta(hours=1))
        i.refresh_from_db()
        self.assertEqual(i.duration, timedelta(hours=2))
        self.assertFalse(i.is_active)
        Incident.objects.filter(pk=i.pk).update(started_at=now + timedelta(hours=1), status=S.NEW, resolved_at=None)
        i.refresh_from_db()
        self.assertEqual(i.duration, timedelta(0))  # never negative

    def test_state_helpers(self):
        i = Incident(status=S.NEW)
        self.assertTrue(i.is_active and not i.is_closed)
        for status, active in [(S.INVESTIGATING, True), (S.IDENTIFIED, True), (S.MONITORING, True), (S.RESOLVED, False), (S.CLOSED, False)]:
            i.status = status
            self.assertEqual(i.is_active, active, status)
        self.assertTrue(i.is_closed)


# ===================================================================== declare
class DeclareTests(World):
    def test_declare_records_everything(self):
        t1, t2 = new_ticket(self.req, "T1"), new_ticket(self.req, "T2")
        started = timezone.now() - timedelta(hours=2)
        i = self.declare(actor=self.tm, affected_service="ERP", impact="All finance users", started_at=started, vendor=self.acme,
                         owner=self.sup, tickets=[t1, t2])
        self.assertEqual((i.status, i.owner, i.vendor, i.reported_by, i.severity, i.started_at), (S.INVESTIGATING, self.sup, self.acme, self.tm, "sev2", started))
        self.assertEqual(i.tickets.count(), 2)
        fields = list(i.updates.values_list("field", flat=True))
        for expected in ("status", "owner", "vendor", "linked ticket"):
            self.assertIn(expected, fields)
        log = AuditLog.objects.get(action="create", object_id=str(i.pk), content_type__model="incident")
        self.assertEqual((log.actor, log.changes["owner"], log.changes["linked_tickets"][1]), (self.tm, [None, "sup"], [t1.number, t2.number]))
        for t in (t1, t2):
            self.assertTrue(TicketHistory.objects.filter(ticket=t, field="incident", new_value=f"Linked to {i.number}").exists())

    def test_without_owner_it_starts_new(self):
        i = self.declare()
        self.assertEqual((i.status, i.owner), (S.NEW, None))
        self.assertAlmostEqual((timezone.now() - i.started_at).total_seconds(), 0, delta=5)

    def test_validation(self):
        with self.assertRaises(ValidationError):
            self.declare(started_at=timezone.now() + timedelta(hours=1))
        self.declare(started_at=timezone.now() + timedelta(minutes=2))  # small clock differences are tolerated
        with self.assertRaises(ValidationError):
            self.declare(vendor=Vendor.objects.create(name="Dormant", status="inactive"))
        with self.assertRaises(ValidationError):
            self.declare(owner=self.req)
        with self.assertRaises(ValidationError):
            self.declare(owner=self.v1)
        self.assertEqual(Incident.objects.count(), 1)

    def test_failure_rolls_everything_back_including_the_number(self):
        with mock.patch("apps.incidents.services.log_action", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                self.declare()
        self.assertEqual(Incident.objects.count(), 0)
        self.assertEqual(IncidentCounter.objects.filter(last_number__gt=0).count(), 0)


# ===================================================================== assignment
class AssignTests(World):
    def setUp(self):
        super().setUp()
        self.i = self.declare()
        Notification.objects.all().delete()

    def test_assigning_opens_a_new_incident(self):
        changes = services.assign_incident(incident=self.i, actor=self.tm, owner=self.sup, vendor=self.acme)
        self.i.refresh_from_db()
        self.assertEqual((self.i.owner, self.i.vendor, self.i.status), (self.sup, self.acme, S.INVESTIGATING))
        self.assertEqual(set(changes), {"owner", "vendor", "status"})
        self.assertEqual({u.field for u in self.i.updates.all()} >= {"owner", "vendor", "status"}, True)
        self.assertEqual(AuditLog.objects.get(action="assign", object_id=str(self.i.pk)).changes["owner"], [None, "sup"])

    def test_reassign_unassign_and_noop(self):
        services.assign_incident(incident=self.i, actor=self.tm, owner=self.sup, vendor=None)
        services.assign_incident(incident=self.i, actor=self.tm, owner=self.sup2, vendor=None)
        services.assign_incident(incident=self.i, actor=self.tm, owner=None, vendor=None)
        self.i.refresh_from_db()
        self.assertEqual((self.i.owner, self.i.status), (None, S.INVESTIGATING))
        self.assertEqual(services.assign_incident(incident=self.i, actor=self.tm, owner=None, vendor=None), {})

    def test_validation_and_rollback(self):
        with self.assertRaises(ValidationError):
            services.assign_incident(incident=self.i, actor=self.tm, owner=self.req, vendor=None)
        with self.assertRaises(ValidationError):
            services.assign_incident(incident=self.i, actor=self.tm, owner=self.sup, vendor=Vendor.objects.create(name="D", status="inactive"))
        self.i.refresh_from_db()
        self.assertIsNone(self.i.owner)
        self.assertFalse(self.i.updates.filter(field="owner").exists())  # nothing half-done
        Incident.objects.filter(pk=self.i.pk).update(status=S.CLOSED)
        self.i.refresh_from_db()
        with self.assertRaises(ValidationError):
            services.assign_incident(incident=self.i, actor=self.tm, owner=self.sup, vendor=None)

    def test_assignable_owners(self):
        make_user("gone", "Support Staff", is_active=False)
        root = User.objects.create_superuser("root", "root@example.test", PW)
        names = set(services.assignable_owners(self.tm).values_list("username", flat=True))
        self.assertEqual(names, {"tm", "adm", "sup", "sup2"})  # not requester, auditor, vendor manager, vendor user, inactive, superuser
        self.assertIn("root", set(services.assignable_owners(root).values_list("username", flat=True)))


# ===================================================================== workflow
class WorkflowTests(World):
    def setUp(self):
        super().setUp()
        self.i = self.declare(severity="sev3", owner=self.sup)

    def go(self, status, actor=None, **kw):
        return services.change_status(incident=Incident.objects.get(pk=self.i.pk), actor=actor or self.sup, new_status=status, **kw)

    def test_normal_path_with_timestamps(self):
        for status in (S.IDENTIFIED, S.MONITORING):
            self.go(status)
        self.go(S.RESOLVED, resolution_notes="Restarted the posting service")
        i = Incident.objects.get(pk=self.i.pk)
        self.assertEqual((i.status, i.resolution_notes), (S.RESOLVED, "Restarted the posting service"))
        self.assertIsNotNone(i.resolved_at)
        self.go(S.CLOSED)
        i.refresh_from_db()
        self.assertIsNotNone(i.closed_at)
        self.assertEqual(AuditLog.objects.filter(action="status_change", object_id=str(i.pk)).count(), 4)

    def test_invalid_transitions(self):
        for start, target in [(S.NEW, S.CLOSED), (S.INVESTIGATING, S.CLOSED), (S.RESOLVED, S.IDENTIFIED), (S.CLOSED, S.RESOLVED), (S.CLOSED, S.MONITORING)]:
            Incident.objects.filter(pk=self.i.pk).update(status=start)
            with self.assertRaises(ValidationError, msg=f"{start}->{target}"):
                self.go(target, resolution_notes="x", root_cause="x", reason="x")
        Incident.objects.filter(pk=self.i.pk).update(status=S.INVESTIGATING)
        with self.assertRaises(ValidationError):
            self.go(S.INVESTIGATING)

    def test_resolving_needs_notes_unless_already_documented(self):
        with self.assertRaises(ValidationError):
            self.go(S.RESOLVED)
        with self.assertRaises(ValidationError):
            self.go(S.RESOLVED, resolution_notes="   ")
        services.update_documentation(incident=Incident.objects.get(pk=self.i.pk), actor=self.sup, resolution_notes="Already written", root_cause="", preventive_actions="")
        self.go(S.RESOLVED)  # fine now
        self.assertEqual(Incident.objects.get(pk=self.i.pk).status, S.RESOLVED)

    def test_major_incidents_need_a_root_cause_to_close(self):
        major = self.declare(severity="sev1", owner=self.sup)
        services.change_status(incident=major, actor=self.sup, new_status=S.RESOLVED, resolution_notes="Fixed")
        with self.assertRaises(ValidationError) as ctx:
            services.change_status(incident=Incident.objects.get(pk=major.pk), actor=self.tm, new_status=S.CLOSED)
        self.assertIn("root cause", str(ctx.exception))
        services.change_status(incident=Incident.objects.get(pk=major.pk), actor=self.tm, new_status=S.CLOSED, root_cause="Disk full on the DB server")
        self.assertEqual(Incident.objects.get(pk=major.pk).root_cause, "Disk full on the DB server")
        sev2 = self.declare(severity="sev2", owner=self.sup)
        services.update_documentation(incident=sev2, actor=self.sup, resolution_notes="x", root_cause="Known cause", preventive_actions="")
        services.change_status(incident=sev2, actor=self.sup, new_status=S.RESOLVED)
        services.change_status(incident=Incident.objects.get(pk=sev2.pk), actor=self.tm, new_status=S.CLOSED)  # documented earlier

    def test_minor_incidents_can_close_without_root_cause(self):
        for sev in ("sev3", "sev4"):
            i = self.declare(severity=sev, owner=self.sup)
            services.change_status(incident=i, actor=self.sup, new_status=S.RESOLVED, resolution_notes="ok")
            services.change_status(incident=Incident.objects.get(pk=i.pk), actor=self.tm, new_status=S.CLOSED)

    def test_reopening(self):
        self.go(S.RESOLVED, resolution_notes="Fixed")
        with self.assertRaises(ValidationError):
            self.go(S.INVESTIGATING, actor=self.tm)
        self.go(S.INVESTIGATING, actor=self.tm, reason="Failed again on Monday")
        i = Incident.objects.get(pk=self.i.pk)
        self.assertEqual((i.status, i.resolved_at, i.closed_at, i.resolution_notes), (S.INVESTIGATING, None, None, "Fixed"))
        self.assertTrue(i.updates.filter(kind="comment", message="Reopened: Failed again on Monday").exists())
        self.assertEqual(AuditLog.objects.filter(action="reopen", object_id=str(i.pk)).count(), 1)
        self.go(S.RESOLVED, resolution_notes="Fixed properly")
        self.go(S.CLOSED)
        self.go(S.INVESTIGATING, actor=self.tm, reason="Regression")  # reopen from closed
        self.assertIsNone(Incident.objects.get(pk=self.i.pk).closed_at)

    def test_linked_tickets_get_history_on_resolve_and_reopen(self):
        t = new_ticket(self.req)
        services.link_ticket(incident=Incident.objects.get(pk=self.i.pk), ticket=t, actor=self.sup)
        self.go(S.RESOLVED, resolution_notes="ok")
        self.assertTrue(TicketHistory.objects.filter(ticket=t, field="incident", new_value=f"{self.i.number} resolved").exists())
        self.go(S.INVESTIGATING, actor=self.tm, reason="again")
        self.assertTrue(TicketHistory.objects.filter(ticket=t, field="incident", new_value=f"{self.i.number} reopened").exists())

    def test_allowed_choices_follow_permissions(self):
        values = lambda user, status: {v for v, _ in services.allowed_status_choices(user, Incident(status=status))}
        self.assertEqual(values(self.sup, S.INVESTIGATING), {"identified", "monitoring", "resolved"})
        self.assertEqual(values(self.tm, S.RESOLVED), {"closed", "investigating"})
        self.assertEqual(values(self.sup, S.RESOLVED), set())          # support staff cannot close or reopen
        self.assertEqual(values(self.sup, S.CLOSED), set())
        self.assertEqual(values(self.tm, S.CLOSED), {"investigating"})
        for user in (self.aud, self.vm, self.req, self.v1):
            self.assertEqual(values(user, S.INVESTIGATING), set())

    def test_failed_validation_leaves_no_trace(self):
        before = self.i.updates.count()
        with self.assertRaises(ValidationError):
            self.go(S.RESOLVED)
        self.assertEqual(Incident.objects.get(pk=self.i.pk).status, S.INVESTIGATING)
        self.assertEqual(self.i.updates.count(), before)


# ===================================================================== edit / documentation / updates / links
class EditAndDocumentationTests(World):
    def setUp(self):
        super().setUp()
        self.i = self.declare(severity="sev3", owner=self.sup, started_at=timezone.now() - timedelta(hours=5))

    def edit(self, **over):
        data = dict(title=self.i.title, description=self.i.description, severity=self.i.severity, affected_service=self.i.affected_service,
                    impact=self.i.impact, started_at=self.i.started_at)
        data.update(over)
        return services.update_details(incident=Incident.objects.get(pk=self.i.pk), actor=self.sup, **data)

    def test_diff_timeline_and_audit(self):
        changes = self.edit(severity="sev1", title="ERP outage", description="New text", affected_service="ERP")
        self.assertEqual(set(changes), {"severity", "title", "description", "affected_service"})
        self.assertEqual(changes["severity"], ["SEV3 - Medium", "SEV1 - Critical"])
        self.assertEqual(changes["description"], ["(changed)", "(changed)"])
        fields = set(self.i.updates.values_list("field", flat=True))
        self.assertTrue({"severity", "title", "description", "affected service"} <= fields)
        self.assertEqual(AuditLog.objects.filter(action="update", object_id=str(self.i.pk), content_type__model="incident").count(), 1)

    def test_no_change_no_records(self):
        before = self.i.updates.count()
        self.assertEqual(self.edit(), {})
        self.assertEqual(self.i.updates.count(), before)

    def test_start_time_rules(self):
        with self.assertRaises(ValidationError):
            self.edit(started_at=timezone.now() + timedelta(hours=2))
        services.change_status(incident=Incident.objects.get(pk=self.i.pk), actor=self.sup, new_status=S.RESOLVED, resolution_notes="ok")
        with self.assertRaises(ValidationError):
            self.edit(started_at=timezone.now() + timedelta(minutes=1))  # after the resolution time
        self.edit(started_at=self.i.started_at - timedelta(hours=1))

    def test_closed_incidents_are_read_only(self):
        Incident.objects.filter(pk=self.i.pk).update(status=S.CLOSED)
        with self.assertRaises(ValidationError):
            self.edit(title="Nope")

    def test_documentation_can_be_written_at_any_time(self):
        inc = Incident.objects.get(pk=self.i.pk)
        changes = services.update_documentation(incident=inc, actor=self.sup, resolution_notes="Notes", root_cause="Cause", preventive_actions="")
        self.assertEqual(set(changes), {"resolution_notes", "root_cause"})
        self.assertEqual(services.update_documentation(incident=inc, actor=self.sup, resolution_notes="Notes", root_cause="Cause", preventive_actions=""), {})
        Incident.objects.filter(pk=self.i.pk).update(status=S.CLOSED)
        inc.refresh_from_db()
        services.update_documentation(incident=inc, actor=self.tm, resolution_notes="Notes", root_cause="Cause", preventive_actions="Add monitoring")  # post-incident review
        self.assertEqual(Incident.objects.get(pk=self.i.pk).preventive_actions, "Add monitoring")
        log = AuditLog.objects.filter(action="update", object_id=str(self.i.pk), content_type__model="incident").latest("id")
        self.assertNotIn("Add monitoring", str(log.changes))  # free text never copied to the audit log

    def test_updates(self):
        u = services.add_update(incident=Incident.objects.get(pk=self.i.pk), author=self.sup, message="  Vendor engaged  ")
        self.assertEqual((u.kind, u.message, u.author_username), ("comment", "Vendor engaged", "sup"))
        log = AuditLog.objects.get(action="comment", object_id=str(self.i.pk))
        self.assertNotIn("Vendor engaged", str(log.changes))
        Incident.objects.filter(pk=self.i.pk).update(status=S.CLOSED)
        with self.assertRaises(ValidationError):
            services.add_update(incident=Incident.objects.get(pk=self.i.pk), author=self.sup, message="late")


class TicketLinkTests(World):
    def setUp(self):
        super().setUp()
        self.i = self.declare(owner=self.sup)
        self.t = new_ticket(self.req, "Posting error")

    def test_find_ticket_normalises_and_respects_visibility(self):
        self.assertEqual(services.find_ticket(self.sup, f"  {self.t.number.lower()} "), self.t)
        for bad in ("", "   ", "TKT-1999-000001"):
            with self.assertRaises(ValidationError):
                services.find_ticket(self.sup, bad)
        other = make_user("other", "Requester")
        with self.assertRaises(ValidationError):
            services.find_ticket(other, self.t.number)  # a requester cannot reach someone else's ticket

    def test_link_and_unlink(self):
        services.link_ticket(incident=self.i, ticket=self.t, actor=self.sup)
        self.assertEqual(list(self.i.tickets.all()), [self.t])
        self.assertTrue(self.i.updates.filter(field="linked ticket", new_value=self.t.number).exists())
        self.assertTrue(TicketHistory.objects.filter(ticket=self.t, field="incident", new_value=f"Linked to {self.i.number}").exists())
        self.assertEqual(AuditLog.objects.get(action="update", object_id=str(self.i.pk), content_type__model="incident").changes["linked_ticket"], [None, self.t.number])
        with self.assertRaises(ValidationError):
            services.link_ticket(incident=self.i, ticket=self.t, actor=self.sup)
        services.unlink_ticket(incident=self.i, ticket=self.t, actor=self.sup)
        self.assertEqual(self.i.tickets.count(), 0)
        self.assertTrue(TicketHistory.objects.filter(ticket=self.t, field="incident", new_value="Unlinked").exists())
        with self.assertRaises(ValidationError):
            services.unlink_ticket(incident=self.i, ticket=self.t, actor=self.sup)

    def test_cannot_link_a_ticket_the_actor_cannot_see(self):
        other = make_user("other", "Requester")
        with self.assertRaises(ValidationError):
            services.link_ticket(incident=self.i, ticket=self.t, actor=other)
        self.assertEqual(self.i.tickets.count(), 0)

    def test_closed_incident_links_are_frozen(self):
        services.link_ticket(incident=self.i, ticket=self.t, actor=self.sup)
        Incident.objects.filter(pk=self.i.pk).update(status=S.CLOSED)
        inc = Incident.objects.get(pk=self.i.pk)
        with self.assertRaises(ValidationError):
            services.unlink_ticket(incident=inc, ticket=self.t, actor=self.sup)
        with self.assertRaises(ValidationError):
            services.link_ticket(incident=inc, ticket=new_ticket(self.req), actor=self.sup)

    def test_a_ticket_can_belong_to_several_incidents(self):
        j = self.declare(title="Second")
        services.link_ticket(incident=self.i, ticket=self.t, actor=self.sup)
        services.link_ticket(incident=j, ticket=self.t, actor=self.sup)
        self.assertEqual(self.t.incidents.count(), 2)


# ===================================================================== visibility + roles
class VisibilityAndRolesTests(World):
    def test_role_grants(self):
        def codes(role):
            return set(Group.objects.get(name=role).permissions.filter(content_type__app_label="incidents").values_list("codename", flat=True))
        full = {"view_incident", "add_incident", "change_incident", "assign_incident", "resolve_incident", "close_incident", "reopen_incident",
                "link_ticket", "add_incidentupdate", "view_incidentupdate"}
        self.assertEqual(codes("System Administrator"), full)
        self.assertEqual(codes("Ticket Manager"), full)
        self.assertEqual(codes("Support Staff"), {"view_incident", "add_incident", "change_incident", "resolve_incident", "link_ticket",
                                                  "add_incidentupdate", "view_incidentupdate"})
        self.assertEqual(codes("Vendor Manager"), {"view_incident", "view_incidentupdate"})
        self.assertEqual(codes("Auditor"), {"view_incident", "view_incidentupdate"})
        self.assertEqual(codes("Requester"), set())
        self.assertEqual(codes("Vendor User"), {"view_incident", "view_incidentupdate", "add_incidentupdate"})  # incidents/0003 + 0004 (owner requests Dec 2026)
        for role in Group.objects.values_list("name", flat=True):
            self.assertFalse({c for c in codes(role) if c.startswith("delete_")}, role)

    def test_vendor_scoping_is_defensive(self):
        mine, other = self.declare(vendor=self.acme), self.declare(title="Other vendor")
        self.v1.user_permissions.add(Permission.objects.get(codename="view_incident"))
        v1 = User.objects.get(pk=self.v1.pk)
        self.assertEqual(set(services.visible_incidents(v1).values_list("pk", flat=True)), {mine.pk})
        self.assertTrue(services.can_view(v1, mine))
        self.assertFalse(services.can_view(v1, other))
        self.assertEqual(set(services.visible_incidents(self.sup).values_list("pk", flat=True)), {mine.pk, other.pk})
        self.login("v1")
        self.assertEqual(self.client.get(reverse("incidents:incident_detail", args=[other.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse("incidents:incident_detail", args=[mine.pk])).status_code, 200)
        r = self.client.get(reverse("incidents:incident_list"))
        self.assertEqual([i.pk for i in r.context["incidents"]], [mine.pk])
        self.assertNotIn("vendor", r.context["filter_form"].fields)

    def test_page_access_matrix(self):
        inc = self.declare(owner=self.sup)
        urls = {
            "list": reverse("incidents:incident_list"), "detail": reverse("incidents:incident_detail", args=[inc.pk]),
            "create": reverse("incidents:incident_create"), "edit": reverse("incidents:incident_edit", args=[inc.pk]),
            "document": reverse("incidents:incident_document", args=[inc.pk]),
        }
        expect = {
            "tm": {"list", "detail", "create", "edit", "document"}, "adm": {"list", "detail", "create", "edit", "document"},
            "sup": {"list", "detail", "create", "edit", "document"}, "aud": {"list", "detail"}, "vm": {"list", "detail"},
            "req": set(), "v1": {"list"},
        }
        for user, allowed in expect.items():
            self.login(user)
            for name, url in urls.items():
                expected = 200 if name in allowed else 403
                if user == "v1" and name == "detail":
                    expected = 404  # vendor users may view incidents, but only their own vendor's (this one has no vendor)
                self.assertEqual(self.client.get(url).status_code, expected, f"{user}:{name}")
        self.client.logout()
        for url in urls.values():
            self.assertEqual(self.client.get(url).status_code, 302)

    def test_post_endpoints_enforce_permissions(self):
        inc = self.declare(owner=self.sup)
        t = new_ticket(self.req)
        posts = {
            "assign": (reverse("incidents:incident_assign", args=[inc.pk]), {"owner": self.sup2.pk}),
            "take": (reverse("incidents:incident_take", args=[inc.pk]), {}),
            "status": (reverse("incidents:incident_status", args=[inc.pk]), {"status": "identified"}),
            "update": (reverse("incidents:incident_update_add", args=[inc.pk]), {"message": "x"}),
            "link": (reverse("incidents:incident_link", args=[inc.pk]), {"ticket_number": t.number}),
            "unlink": (reverse("incidents:incident_unlink", args=[inc.pk, t.pk]), {}),
            "from_ticket": (reverse("incidents:ticket_link_incident", args=[t.pk]), {"incident": inc.pk}),
        }
        allowed = {"tm": set(posts), "sup": {"take", "status", "update", "link", "unlink", "from_ticket"}, "aud": set(), "vm": set(), "req": set(), "v1": set()}
        for user, ok in allowed.items():
            self.login(user)
            for name, (url, data) in posts.items():
                status = self.client.post(url, data).status_code
                if name in ok:
                    self.assertIn(status, (302,), f"{user}:{name}")
                else:
                    if user == "v1" and name in ("status", "update"):  # may view incidents and post updates, but this one is not their vendor's: hidden
                        self.assertEqual(status, 404, f"{user}:{name}")
                    else:
                        self.assertEqual(status, 403, f"{user}:{name}")
        self.login("tm")
        for name, (url, _) in posts.items():
            self.assertEqual(self.client.get(url).status_code, 405, name)

    def test_sidebar_entries(self):
        for user, shown, can_declare in [("tm", True, True), ("sup", True, True), ("aud", True, False), ("vm", True, False), ("req", False, False), ("v1", True, False)]:
            self.login(user)
            html = self.client.get(reverse("dashboard:home")).content.decode()
            self.assertEqual(reverse("incidents:incident_list") in html, shown, user)
            self.assertEqual(reverse("incidents:incident_create") in html, can_declare, user)


# ===================================================================== pages and flows
class CreatePageTests(World):
    def payload(self, **over):
        data = {"title": "VPN down", "description": "Cannot connect", "severity": "sev2", "affected_service": "VPN", "impact": "Remote staff",
                "started_at": (timezone.localtime() - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M"), "vendor": "", "tickets_text": ""}
        data.update(over)
        return data

    def test_support_staff_declare_without_owner_field(self):
        self.login("sup")
        page = self.client.get(reverse("incidents:incident_create"))
        self.assertNotIn("owner", page.context["form"].fields)
        self.assertIn("tickets_text", page.context["form"].fields)
        self.assertContains(page, "Complete outage or data loss")
        r = self.client.post(reverse("incidents:incident_create"), self.payload())
        i = Incident.objects.get()
        self.assertRedirects(r, reverse("incidents:incident_detail", args=[i.pk]))
        self.assertEqual((i.reported_by, i.owner, i.status, i.severity), (self.sup, None, S.NEW, "sev2"))
        self.assertAlmostEqual((timezone.now() - i.started_at).total_seconds(), 3600, delta=120)

    def test_manager_can_set_owner_vendor_and_link_tickets(self):
        t1, t2 = new_ticket(self.req, "A"), new_ticket(self.req, "B")
        self.login("tm")
        page = self.client.get(reverse("incidents:incident_create"))
        self.assertIn("owner", page.context["form"].fields)
        self.client.post(reverse("incidents:incident_create"), self.payload(owner=self.sup.pk, vendor=self.acme.pk, tickets_text=f"{t1.number}, {t2.number.lower()}"))
        i = Incident.objects.get()
        self.assertEqual((i.owner, i.vendor, i.status, i.tickets.count()), (self.sup, self.acme, S.INVESTIGATING, 2))

    def test_validation(self):
        self.login("tm")
        url = reverse("incidents:incident_create")
        future = (timezone.localtime() + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
        self.assertContains(self.client.post(url, self.payload(started_at=future)), "start time cannot be in the future")
        self.assertContains(self.client.post(url, self.payload(tickets_text="TKT-2000-000001")), "No ticket")
        self.assertEqual(self.client.post(url, self.payload(title="  ")).status_code, 200)
        self.assertEqual(self.client.post(url, self.payload(severity="sev9")).status_code, 200)
        self.assertEqual(self.client.post(url, self.payload(started_at="yesterday")).status_code, 200)
        self.assertEqual(self.client.post(url, self.payload(owner=self.req.pk)).status_code, 200)
        self.assertEqual(Incident.objects.count(), 0)

    def test_declare_from_a_ticket_prefills_and_links(self):
        t = new_ticket(self.req, "Cannot post vouchers")
        self.login("sup")
        page = self.client.get(reverse("incidents:incident_create"), {"ticket": t.pk})
        initial = page.context["form"].initial
        self.assertEqual((initial["title"], initial["tickets_text"], initial["affected_service"]), ("Cannot post vouchers", t.number, "Software issue"))
        self.client.post(reverse("incidents:incident_create"), self.payload(title="Voucher posting outage", tickets_text=t.number))
        self.assertEqual(list(Incident.objects.get().tickets.all()), [t])

    def test_prefill_ignores_tickets_the_user_cannot_see(self):
        other = make_user("other", "Requester")
        t = new_ticket(other)
        self.login("v1")  # vendor user: may view incidents, never declare them
        self.assertEqual(self.client.get(reverse("incidents:incident_create"), {"ticket": t.pk}).status_code, 403)
        group = Group.objects.create(name="Declarer")
        group.permissions.add(*Permission.objects.filter(codename__in=["view_incident", "add_incident", "view_ticket"]))
        make_user("declarer").groups.add(group)  # can declare but cannot see other people's tickets
        self.login("declarer")
        self.assertEqual(self.client.get(reverse("incidents:incident_create"), {"ticket": t.pk}).context["form"].initial, {})

    def test_failed_audit_rolls_back_declaration(self):
        self.login("tm")
        self.client.raise_request_exception = False
        with mock.patch("apps.incidents.services.log_action", side_effect=RuntimeError("boom")):
            r = self.client.post(reverse("incidents:incident_create"), self.payload())
        self.assertEqual(r.status_code, 500)
        self.assertEqual(Incident.objects.count(), 0)


class DetailPageAndActionTests(World):
    def setUp(self):
        super().setUp()
        self.t = new_ticket(self.req, "Posting error")
        self.i = self.declare(owner=self.sup, affected_service="ERP", impact="Finance blocked", tickets=[self.t])

    def url(self, name, *args):
        return reverse(f"incidents:{name}", args=args or [self.i.pk])

    def test_detail_content(self):
        self.login("sup")
        r = self.client.get(self.url("incident_detail"))
        for text in (self.i.number, "ERP posting down", "Finance blocked", "Timeline", "Linked tickets", self.t.number, "Duration so far", "Resolution documentation"):
            self.assertContains(r, text)
        self.assertTrue(r.context["can_edit"] and r.context["can_document"])
        self.assertFalse(r.context["can_take"])  # already owned
        self.assertNotIn("assign_form", r.context)
        self.login("tm")
        self.assertIn("assign_form", self.client.get(self.url("incident_detail")).context)

    def test_read_only_roles_see_no_actions(self):
        for user in ("aud", "vm"):
            self.login(user)
            r = self.client.get(self.url("incident_detail"))
            self.assertEqual(r.status_code, 200)
            for key in ("assign_form", "update_form", "link_form", "status_form"):
                self.assertFalse(r.context.get(key), (user, key))
            self.assertFalse(r.context["can_edit"] or r.context["can_take"] or r.context["can_document"])

    def test_linked_ticket_hidden_when_the_viewer_cannot_open_it(self):
        group = Group.objects.create(name="Incident only")
        group.permissions.add(Permission.objects.get(codename="view_incident"))
        make_user("viewer").groups.add(group)
        self.login("viewer")
        r = self.client.get(self.url("incident_detail"))
        self.assertContains(r, self.t.number)
        self.assertContains(r, "Restricted")
        self.assertEqual(len(r.context["links"]), 1)
        self.assertNotContains(r, reverse("tickets:ticket_detail", args=[self.t.pk]))

    def test_take_ownership(self):
        free = self.declare(title="Unowned")
        self.login("sup2")
        self.client.post(self.url("incident_take", free.pk))
        free.refresh_from_db()
        self.assertEqual((free.owner, free.status), (self.sup2, S.INVESTIGATING))
        self.client.post(self.url("incident_take", free.pk))  # already owned
        self.assertEqual(AuditLog.objects.filter(action="assign", object_id=str(free.pk)).count(), 1)

    def test_manager_assigns_owner_and_vendor(self):
        self.login("tm")
        r = self.client.post(self.url("incident_assign"), {"owner": self.sup2.pk, "vendor": self.acme.pk})
        self.assertRedirects(r, self.url("incident_detail"))
        self.i.refresh_from_db()
        self.assertEqual((self.i.owner, self.i.vendor), (self.sup2, self.acme))
        self.client.post(self.url("incident_assign"), {"owner": self.req.pk, "vendor": self.acme.pk})  # invalid choice
        self.i.refresh_from_db()
        self.assertEqual(self.i.owner, self.sup2)

    def test_status_flow_through_the_page(self):
        self.login("sup")
        self.client.post(self.url("incident_status"), {"status": "resolved"})  # notes missing
        self.i.refresh_from_db()
        self.assertEqual(self.i.status, S.INVESTIGATING)
        r = self.client.post(self.url("incident_status"), {"status": "resolved", "resolution_notes": "Restarted posting service", "root_cause": "Memory leak"}, follow=True)
        self.assertContains(r, "Status changed to resolved")
        self.i.refresh_from_db()
        self.assertEqual((self.i.status, self.i.root_cause), (S.RESOLVED, "Memory leak"))
        self.assertContains(self.client.get(self.url("incident_detail")), "Restarted posting service")
        self.assertEqual(self.client.post(self.url("incident_status"), {"status": "closed"}).status_code, 403)  # support staff cannot close
        self.login("tm")
        self.client.post(self.url("incident_status"), {"status": "closed"})
        self.i.refresh_from_db()
        self.assertEqual(self.i.status, S.CLOSED)
        self.client.post(self.url("incident_status"), {"status": "investigating", "reason": ""})  # reason required
        self.i.refresh_from_db()
        self.assertEqual(self.i.status, S.CLOSED)
        self.client.post(self.url("incident_status"), {"status": "investigating", "reason": "Back again"})
        self.i.refresh_from_db()
        self.assertEqual(self.i.status, S.INVESTIGATING)

    def test_closing_a_major_incident_without_root_cause_is_refused_on_the_page(self):
        services.change_status(incident=Incident.objects.get(pk=self.i.pk), actor=self.sup, new_status=S.RESOLVED, resolution_notes="Fixed")
        self.login("tm")
        r = self.client.post(self.url("incident_status"), {"status": "closed"}, follow=True)
        self.assertContains(r, "need a documented root cause")
        self.assertEqual(Incident.objects.get(pk=self.i.pk).status, S.RESOLVED)

    def test_updates_and_timeline(self):
        self.login("sup")
        self.client.post(self.url("incident_update_add"), {"message": "Vendor has been engaged"})
        r = self.client.get(self.url("incident_detail"))
        self.assertContains(r, "Vendor has been engaged")
        self.assertEqual(self.client.post(self.url("incident_update_add"), {"message": "   "}, follow=True).status_code, 200)
        self.assertEqual(self.i.updates.filter(kind="comment").count(), 1)
        times = [u.created_at for u in r.context["updates"]]
        self.assertEqual(times, sorted(times))

    def test_link_and_unlink_pages(self):
        t2 = new_ticket(self.req, "Second ticket")
        self.login("sup")
        r = self.client.post(self.url("incident_link"), {"ticket_number": t2.number.lower()}, follow=True)
        self.assertContains(r, f"{t2.number} linked")
        r = self.client.post(self.url("incident_link"), {"ticket_number": t2.number}, follow=True)
        self.assertContains(r, "already linked")
        r = self.client.post(self.url("incident_link"), {"ticket_number": "TKT-1-1"}, follow=True)
        self.assertContains(r, "No ticket")
        self.assertEqual(self.i.tickets.count(), 2)
        r = self.client.post(self.url("incident_unlink", self.i.pk, t2.pk), follow=True)
        self.assertContains(r, "unlinked")
        self.assertEqual(self.i.tickets.count(), 1)

    def test_edit_and_documentation_pages(self):
        self.login("sup")
        r = self.client.post(self.url("incident_edit"), {"title": "ERP posting outage", "description": self.i.description, "severity": "sev1",
                                                         "affected_service": "ERP", "impact": self.i.impact,
                                                         "started_at": timezone.localtime(self.i.started_at).strftime("%Y-%m-%dT%H:%M")})
        self.assertRedirects(r, self.url("incident_detail"))
        self.i.refresh_from_db()
        self.assertEqual((self.i.title, self.i.severity), ("ERP posting outage", "sev1"))
        r = self.client.post(self.url("incident_document"), {"resolution_notes": "Steps", "root_cause": "Cause", "preventive_actions": "Follow-up"})
        self.assertRedirects(r, self.url("incident_detail"))
        self.i.refresh_from_db()
        self.assertEqual((self.i.resolution_notes, self.i.root_cause, self.i.preventive_actions), ("Steps", "Cause", "Follow-up"))
        self.assertContains(self.client.get(self.url("incident_document")), "Steps")

    def test_closed_incident_cannot_be_edited_from_the_page(self):
        Incident.objects.filter(pk=self.i.pk).update(status=S.CLOSED)
        self.login("tm")
        self.assertRedirects(self.client.get(self.url("incident_edit")), self.url("incident_detail"))
        page = self.client.get(self.url("incident_detail"))
        self.assertContains(page, "This incident is closed")
        self.assertFalse(page.context.get("update_form") or page.context.get("link_form") or page.context["can_edit"])

    def test_actions_on_other_incident_pk_404(self):
        self.login("tm")
        self.assertEqual(self.client.post(reverse("incidents:incident_take", args=[99999])).status_code, 404)


class ListPageTests(World):
    @classmethod
    def setUpTestData(cls):
        pass

    def setUp(self):
        super().setUp()
        self.a = self.declare(title="Outage A", severity="sev1", owner=self.sup, affected_service="ERP")
        self.b = self.declare(title="Slow B", severity="sev3", vendor=self.acme)
        self.c = self.declare(title="Minor C", severity="sev4", owner=self.sup2, actor=self.tm)
        services.change_status(incident=self.c, actor=self.sup2, new_status=S.RESOLVED, resolution_notes="ok")
        for i in range(22):
            self.declare(title=f"Bulk {i:02d}", severity="sev3")
        self.login("tm")

    def titles(self, **params):
        r = self.client.get(reverse("incidents:incident_list"), params)
        self.assertEqual(r.status_code, 200)
        return [i.title for i in r.context["incidents"]]

    def test_pagination_counts_and_header(self):
        r = self.client.get(reverse("incidents:incident_list"))
        self.assertEqual((len(r.context["incidents"]), r.context["paginator"].count), (20, 25))
        self.assertEqual(len(self.client.get(reverse("incidents:incident_list"), {"page": 2}).context["incidents"]), 5)
        counts = {value: count for _, count, value in r.context["active_counts"]}
        self.assertEqual(counts, {"sev1": 1, "sev2": 0, "sev3": 23, "sev4": 0})  # the resolved SEV4 is not counted

    def test_filters(self):
        self.assertEqual(self.titles(q="outage"), ["Outage A"])
        self.assertEqual(self.titles(q=self.b.number), ["Slow B"])
        self.assertEqual(self.titles(q="erp"), ["Outage A"])
        self.assertEqual(self.titles(severity="sev4"), ["Minor C"])
        self.assertEqual(self.titles(status="resolved"), ["Minor C"])
        self.assertEqual(self.titles(owner=self.sup.pk), ["Outage A"])
        self.assertEqual(self.titles(vendor=self.acme.pk), ["Slow B"])
        self.assertEqual(len(self.titles(owner="none", page=1)), 20)
        self.assertNotIn("Minor C", self.titles(status="active", page=1))
        self.assertEqual(self.client.get(reverse("incidents:incident_list"), {"status": "x", "severity": "y", "owner": "zz"}).status_code, 200)

    def test_scopes(self):
        self.login("sup")
        self.assertEqual(self.titles(scope="mine", q="Outage"), ["Outage A"])      # owned and reported by sup
        self.assertEqual(self.titles(scope="mine", q="Minor"), [])                  # owned by sup2, reported by tm
        self.assertEqual(self.titles(scope="unassigned", q="Outage"), [])          # has an owner
        self.assertEqual(self.titles(scope="unassigned", q="Slow"), ["Slow B"])    # no owner, still active
        self.assertEqual(self.titles(scope="active", q="Minor"), [])               # resolved
        self.assertEqual(self.titles(scope="active", q="Outage"), ["Outage A"])
        self.assertEqual(self.client.get(reverse("incidents:incident_list"), {"scope": "bogus"}).context["scope"], "")

    def test_sorting_puts_the_worst_first(self):
        r = self.client.get(reverse("incidents:incident_list"), {"sort": "severity"})
        self.assertEqual(r.context["incidents"][0].title, "Outage A")
        severities = [i.severity for i in r.context["incidents"]]
        self.assertEqual(severities, sorted(severities))
        r = self.client.get(reverse("incidents:incident_list"), {"sort": "-severity"})
        severities = [i.severity for i in r.context["incidents"]]
        self.assertEqual(severities, sorted(severities, reverse=True))
        self.assertEqual(self.client.get(reverse("incidents:incident_list"), {"sort": "x; drop"}).context["sort"], "-created")

    def test_empty_state(self):
        self.assertContains(self.client.get(reverse("incidents:incident_list"), {"q": "zzz-none"}), "No incidents match your filters")


class TicketPageIntegrationTests(World):
    def setUp(self):
        super().setUp()
        self.t = new_ticket(self.req, "Posting error")
        self.i = self.declare(owner=self.sup, tickets=[self.t])
        self.j = self.declare(title="Another incident")

    def test_panel_shows_linked_incidents_and_link_choices(self):
        self.login("sup")
        r = self.client.get(reverse("tickets:ticket_detail", args=[self.t.pk]))
        self.assertContains(r, "Incidents")
        self.assertContains(r, self.i.number)
        self.assertContains(r, "SEV2 - High")
        self.assertContains(r, "Declare")
        self.assertContains(r, f"?ticket={self.t.pk}")
        html = r.content.decode()
        self.assertIn(f'<option value="{self.j.pk}">', html)          # can be linked
        self.assertNotIn(f'<option value="{self.i.pk}">', html)       # already linked

    def test_closed_incidents_are_not_offered(self):
        Incident.objects.filter(pk=self.j.pk).update(status=S.CLOSED)
        self.login("sup")
        self.assertNotIn(f'<option value="{self.j.pk}">', self.client.get(reverse("tickets:ticket_detail", args=[self.t.pk])).content.decode())

    def test_panel_visibility_by_role(self):
        for user, shown in [("tm", True), ("sup", True), ("aud", True), ("vm", True), ("req", False), ("v1", True)]:
            if user == "v1":
                services_ticket = new_ticket(self.req, "For acme")
                tservices.assign_ticket(ticket=services_ticket, actor=self.tm, assignee=self.sup, vendor=self.acme)
                url = reverse("tickets:ticket_detail", args=[services_ticket.pk])
            else:
                url = reverse("tickets:ticket_detail", args=[self.t.pk])
            self.login(user)
            r = self.client.get(url)
            self.assertEqual(r.status_code, 200, user)
            self.assertEqual("Linked incidents" in r.content.decode() or "This ticket is not linked to any incident" in r.content.decode()
                             or self.i.number in r.content.decode(), shown, user)

    def test_auditor_sees_links_but_no_link_form_or_declare_button(self):
        self.login("aud")
        r = self.client.get(reverse("tickets:ticket_detail", args=[self.t.pk]))
        self.assertContains(r, self.i.number)
        self.assertNotContains(r, "Declare")
        self.assertNotContains(r, "ticket_link_incident")

    def test_link_from_the_ticket_page(self):
        self.login("sup")
        r = self.client.post(reverse("incidents:ticket_link_incident", args=[self.t.pk]), {"incident": self.j.pk}, follow=True)
        self.assertContains(r, f"{self.t.number} linked to {self.j.number}")
        self.assertEqual(self.t.incidents.count(), 2)
        r = self.client.post(reverse("incidents:ticket_link_incident", args=[self.t.pk]), {"incident": ""}, follow=True)
        self.assertContains(r, "Choose an incident")
        r = self.client.post(reverse("incidents:ticket_link_incident", args=[self.t.pk]), {"incident": self.j.pk}, follow=True)
        self.assertContains(r, "already linked")

    def test_cannot_link_a_ticket_one_cannot_see(self):
        other = make_user("other", "Requester")
        hidden = new_ticket(other)
        group = Group.objects.create(name="Linker")
        group.permissions.add(*Permission.objects.filter(codename__in=["view_incident", "link_ticket", "view_ticket"]))
        make_user("linker").groups.add(group)
        self.login("linker")
        self.assertEqual(self.client.post(reverse("incidents:ticket_link_incident", args=[hidden.pk]), {"incident": self.j.pk}).status_code, 404)
        self.assertEqual(hidden.incidents.count(), 0)

    def test_ticket_history_shows_incident_events(self):
        self.login("sup")
        self.assertContains(self.client.get(reverse("tickets:ticket_detail", args=[self.t.pk])), f"Linked to {self.i.number}")


# ===================================================================== notifications
class NotificationTests(World):
    def test_sev3_declaration_alerts_managers_only(self):
        i = self.declare(actor=self.sup, severity="sev3")
        self.assertEqual(self.who_got(event_type="incident_declared"), {"tm", "adm"})
        n = self.notes(self.tm).get()
        self.assertEqual((n.link, n.actor), (f"/incidents/{i.pk}/", self.sup))
        self.assertIn(i.number, n.title)
        self.assertIn("SEV3", n.title)

    def test_major_incidents_alert_every_responder(self):
        self.declare(actor=self.sup, severity="sev1", affected_service="ERP")
        self.assertEqual(self.who_got(event_type="incident_declared"), {"tm", "adm", "sup2"})  # not the actor, never requesters/auditors/vendors
        for user in (self.req, self.aud, self.vm, self.v1):
            self.assertEqual(self.notes(user).count(), 0)
        self.assertIn("(ERP)", self.notes(self.tm).get().message)

    def test_declaring_with_an_owner_notifies_the_owner(self):
        self.declare(actor=self.tm, severity="sev4", owner=self.sup)
        self.assertEqual(self.who_got(event_type="incident_declared"), {"adm", "sup"})

    def test_assignment(self):
        i = self.declare()
        Notification.objects.all().delete()
        services.assign_incident(incident=i, actor=self.tm, owner=self.sup, vendor=None)
        self.assertEqual(self.who_got(), {"sup"})
        self.assertEqual(self.notes(self.sup).get().title, f"{i.number} assigned to you")
        Notification.objects.all().delete()
        services.assign_incident(incident=i, actor=self.tm, owner=self.sup2, vendor=None)
        self.assertEqual(self.who_got(), {"sup", "sup2"})
        self.assertEqual(self.notes(self.sup).get().title, f"{i.number} is no longer yours")
        Notification.objects.all().delete()
        services.assign_incident(incident=Incident.objects.get(pk=i.pk), actor=self.sup2, owner=self.sup2, vendor=self.acme)  # vendor only
        self.assertEqual(self.who_got(), {"v1"})  # the vendor's users (owner request 29 Dec 2026), nobody else

    def test_status_changes_reach_owner_reporter_and_managers_of_major_incidents(self):
        minor = self.declare(actor=self.tm, severity="sev3", owner=self.sup)
        Notification.objects.all().delete()
        services.change_status(incident=minor, actor=self.sup, new_status=S.IDENTIFIED)
        self.assertEqual(self.who_got(), {"tm"})  # reporter only; the owner is the actor
        major = self.declare(actor=self.sup, severity="sev1", owner=self.sup2)
        Notification.objects.all().delete()
        services.change_status(incident=major, actor=self.sup2, new_status=S.MONITORING)
        self.assertEqual(self.who_got(), {"sup", "tm", "adm"})
        self.assertEqual(set(Notification.objects.values_list("event_type", flat=True)), {"incident_status"})

    def test_resolving_or_reopening_tells_the_assignees_of_linked_tickets(self):
        t = new_ticket(self.req, "Posting")
        tservices.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup2, vendor=None)
        unassigned = new_ticket(self.req, "No assignee")
        i = self.declare(actor=self.sup, severity="sev3", owner=self.sup, tickets=[t, unassigned])
        Notification.objects.all().delete()
        services.change_status(incident=i, actor=self.sup, new_status=S.RESOLVED, resolution_notes="Fixed the cause")
        n = self.notes(self.sup2).get()
        self.assertEqual((n.link, n.title), (f"/tickets/{t.pk}/", f"Incident {i.number} resolved (linked to {t.number})"))
        self.assertNotIn("Fixed the cause", n.title + n.message)
        self.assertEqual(self.notes(self.req).count(), 0)  # requesters are not told
        Notification.objects.all().delete()
        services.change_status(incident=Incident.objects.get(pk=i.pk), actor=self.tm, new_status=S.INVESTIGATING, reason="again")
        self.assertIn("reopened", self.notes(self.sup2).get().title)

    def test_updates_notify_owner_and_reporter_without_the_text(self):
        i = self.declare(actor=self.tm, owner=self.sup)
        Notification.objects.all().delete()
        services.add_update(incident=i, author=self.sup2, message="Customer phone 01712345678 was used")
        self.assertEqual(self.who_got(), {"sup", "tm"})
        for n in Notification.objects.all():
            self.assertNotIn("01712345678", n.title + n.message)
            self.assertEqual(n.event_type, "incident_update")

    def test_recipients_must_be_allowed_to_view_incidents(self):
        i = self.declare(actor=self.sup, owner=self.sup2, severity="sev3")
        Notification.objects.all().delete()
        User.objects.filter(pk=self.tm.pk).update(is_active=False)
        Group.objects.get(name="Support Staff").permissions.remove(Permission.objects.get(codename="view_incident"))
        services.change_status(incident=Incident.objects.get(pk=i.pk), actor=self.tm, new_status=S.IDENTIFIED)
        self.assertEqual(Notification.objects.count(), 0)  # owner and reporter lost the view permission

    def test_email_switch_for_incident_notifications(self):
        NotificationPreference.objects.create(user=self.tm, email_incidents=False)
        self.declare(actor=self.sup)
        self.assertEqual(self.notes(self.tm).get().email_status, "skipped")
        self.assertEqual(self.notes(self.adm).get().email_status, "pending")

    def test_settings_page_has_the_incident_switch(self):
        self.login("tm")
        self.assertIn("email_incidents", self.client.get(reverse("notifications:settings")).context["form"].fields)

    def test_a_failing_handler_never_breaks_the_incident_action(self):
        i = self.declare(actor=self.sup, owner=self.sup2)
        with mock.patch("apps.notifications.receivers.notify", side_effect=RuntimeError("boom")):
            with self.assertLogs("apps.common.signals", level="ERROR"):
                services.change_status(incident=i, actor=self.sup2, new_status=S.IDENTIFIED)
        self.assertEqual(Incident.objects.get(pk=i.pk).status, S.IDENTIFIED)

    def test_notification_links_open_for_recipients(self):
        self.declare(actor=self.sup, severity="sev1")
        self.login("tm")
        n = self.notes(self.tm).get()
        self.assertEqual(self.client.get(reverse("notifications:open", args=[n.pk]), follow=True).status_code, 200)
        self.assertEqual(self.client.get(n.link).status_code, 200)


# ===================================================================== audit, admin, helpers, end to end
class AuditAdminAndHelperTests(World):
    def test_every_action_is_audited(self):
        t = new_ticket(self.req)
        i = self.declare(actor=self.tm, owner=self.sup, tickets=[t])
        services.update_details(incident=i, actor=self.sup, title="x", description=i.description, severity="sev1", affected_service="", impact="", started_at=i.started_at)
        services.add_update(incident=Incident.objects.get(pk=i.pk), author=self.sup, message="u")
        services.assign_incident(incident=Incident.objects.get(pk=i.pk), actor=self.tm, owner=self.sup2, vendor=None)
        services.change_status(incident=Incident.objects.get(pk=i.pk), actor=self.sup2, new_status=S.RESOLVED, resolution_notes="ok")
        services.change_status(incident=Incident.objects.get(pk=i.pk), actor=self.tm, new_status=S.INVESTIGATING, reason="again")
        services.unlink_ticket(incident=Incident.objects.get(pk=i.pk), ticket=t, actor=self.sup)
        actions = list(AuditLog.objects.filter(object_id=str(i.pk), content_type__model="incident").order_by("id").values_list("action", flat=True))
        self.assertEqual(actions, ["create", "update", "comment", "assign", "status_change", "reopen", "update"])
        self.assertTrue(all(a.actor for a in AuditLog.objects.filter(object_id=str(i.pk), content_type__model="incident")))

    def test_admin_site_is_view_only(self):
        User.objects.create_superuser("root", "root@example.test", PW)
        i = self.declare()
        self.client.login(username="root", password=PW)
        for name in ("incident", "incidentupdate", "incidentticket"):
            self.assertEqual(self.client.get(reverse(f"admin:incidents_{name}_changelist")).status_code, 200, name)
            self.assertEqual(self.client.get(reverse(f"admin:incidents_{name}_add")).status_code, 403, name)
        self.assertEqual(self.client.post(reverse("admin:incidents_incident_delete", args=[i.pk]), {"post": "yes"}).status_code, 403)

    def test_template_helpers(self):
        h = incident_tags.human_duration
        self.assertEqual([h(timedelta(minutes=m)) for m in (0, 12, 60, 135, 1440, 1500, 2 * 1440 + 3 * 60)],
                         ["0 min", "12 min", "1 h", "2 h 15 min", "1 d", "1 d 1 h", "2 d 3 h"])
        self.assertEqual(h("x"), "")
        self.assertEqual([incident_tags.severity_kind(s) for s in ("sev1", "sev2", "sev3", "sev4", "x")], ["danger", "warning", "info", "inactive", "inactive"])
        self.assertEqual(incident_tags.incident_status_kind("resolved"), "done")

    def test_all_pages_render(self):
        t = new_ticket(self.req)
        i = self.declare(owner=self.sup, tickets=[t])
        services.add_update(incident=i, author=self.sup, message="hello")
        self.login("tm")
        for url in [reverse("incidents:incident_list"), reverse("incidents:incident_create"), reverse("incidents:incident_detail", args=[i.pk]),
                    reverse("incidents:incident_edit", args=[i.pk]), reverse("incidents:incident_document", args=[i.pk]),
                    reverse("tickets:ticket_detail", args=[t.pk]), reverse("incidents:incident_list") + "?scope=mine"]:
            self.assertEqual(self.client.get(url).status_code, 200, url)


class EndToEndTests(World):
    def test_full_incident_through_the_web_pages(self):
        t = new_ticket(self.req, "Vouchers cannot be posted")
        sup = self.client_class()
        sup.login(username="sup", password=PW)
        started = (timezone.localtime() - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M")
        with self.captureOnCommitCallbacks(execute=True):
            r = sup.post(reverse("incidents:incident_create"), {"title": "ERP posting outage", "description": "All posting fails", "severity": "sev1",
                                                                "affected_service": "ERP", "impact": "Finance", "started_at": started, "vendor": "",
                                                                "tickets_text": t.number})
        i = Incident.objects.get()
        self.assertRedirects(r, reverse("incidents:incident_detail", args=[i.pk]))
        self.assertEqual(self.who_got(event_type="incident_declared"), {"tm", "adm", "sup2"})  # SEV1 reaches every responder
        mgr = self.client_class()
        mgr.login(username="tm", password=PW)
        with self.captureOnCommitCallbacks(execute=True):
            mgr.post(reverse("incidents:incident_assign", args=[i.pk]), {"owner": self.sup2.pk, "vendor": self.acme.pk})
        owner = self.client_class()
        owner.login(username="sup2", password=PW)
        owner.post(reverse("incidents:incident_update_add", args=[i.pk]), {"message": "Vendor engaged, restarting services"})
        owner.post(reverse("incidents:incident_status", args=[i.pk]), {"status": "resolved", "resolution_notes": "Posting service restarted", "root_cause": "Memory leak in posting job"})
        i.refresh_from_db()
        self.assertEqual(i.status, S.RESOLVED)
        self.assertTrue(TicketHistory.objects.filter(ticket=t, field="incident", new_value=f"{i.number} resolved").exists())
        mgr.post(reverse("incidents:incident_status", args=[i.pk]), {"status": "closed"})
        i.refresh_from_db()
        self.assertEqual(i.status, S.CLOSED)
        page = mgr.get(reverse("incidents:incident_detail", args=[i.pk]))
        for text in ("Memory leak in posting job", "Posting service restarted", "Vendor engaged", "Time to resolve", "Closed"):
            self.assertContains(page, text)
        self.assertEqual(self.notes(self.req).count(), 0)
        self.assertEqual(list(self.notes(self.v1).order_by("pk").values_list("event_type", flat=True)),
                         ["incident_assigned", "incident_update"])  # told of the assignment and the staff update only


class HistoryVisibilityTests(World):
    """Ticket-history lines written by the SLA and incident modules are only shown to users who may see those modules."""

    def test_sla_and_incident_lines_are_hidden_from_requesters(self):
        t = new_ticket(self.req, priority="critical")
        tservices.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=None)
        i = self.declare(tickets=[t])
        TicketHistory.objects.create(ticket=t, actor=None, actor_username="system", field="sla", old_value="", new_value="Resolution SLA breached")
        services.change_status(incident=i, actor=self.sup, new_status=S.RESOLVED, resolution_notes="ok")
        shown = {}
        for user in ("req", "sup", "tm", "aud", "vm"):
            self.login(user)
            r = self.client.get(reverse("tickets:ticket_detail", args=[t.pk]))
            shown[user] = (any(h.field == "sla" for h in r.context["history"]), any(h.field == "incident" for h in r.context["history"]))
            self.assertNotContains(r, "SLA breached") if user == "req" else None
        self.assertEqual(shown["req"], (False, False))
        for user in ("sup", "tm", "aud", "vm"):
            self.assertEqual(shown[user], (True, True), user)

    def test_vendor_user_sees_sla_and_incident_lines(self):  # incident lines since vendor users may view incidents (Dec 2026)
        t = new_ticket(self.req)
        tservices.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=self.acme)
        TicketHistory.objects.create(ticket=t, actor=None, actor_username="system", field="sla", new_value="Resolution SLA breached")
        TicketHistory.objects.create(ticket=t, actor=None, actor_username="system", field="incident", new_value="Linked to INC-2030-000001")
        self.login("v1")
        fields = {h.field for h in self.client.get(reverse("tickets:ticket_detail", args=[t.pk])).context["history"]}
        self.assertIn("sla", fields)
        self.assertIn("incident", fields)

    def test_visible_history_helper(self):
        t = new_ticket(self.req)
        TicketHistory.objects.create(ticket=t, actor=None, field="sla", new_value="x")
        self.assertFalse(tservices.visible_history(self.req, t).filter(field="sla").exists())
        self.assertTrue(tservices.visible_history(self.tm, t).filter(field="sla").exists())
        self.assertTrue(tservices.visible_history(self.req, t).filter(field="status").exists())  # ordinary lines are unaffected
