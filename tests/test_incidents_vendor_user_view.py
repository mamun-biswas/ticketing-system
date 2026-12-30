"""Vendor users may view incidents (owner request 14 Dec 2026, migration incidents/0003) and post updates on the
timeline (owner request 29 Dec 2026, migration incidents/0004).

The default "Vendor User" role holds `view_incident`, `view_incidentupdate` and `add_incidentupdate`. What a vendor
user sees is limited in code to incidents of their own vendor (`visible_incidents`, keyed on `User.vendor`): other incidents answer 404, the list and counts only contain their vendor's incidents, filters never
list other vendors or the owners of other incidents, and posting an update is the only action the page offers.
"""
import importlib
from unittest import mock

from django.apps import apps as django_apps
from django.contrib.auth.models import Group, Permission
from django.core import mail
from django.core.exceptions import ValidationError
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.roles import ROLE_DESCRIPTIONS
from apps.audit_logs.models import AuditAction, AuditLog
from apps.incidents import services
from apps.incidents.models import Incident, IncidentUpdate
from apps.notifications.models import Notification, NotificationPreference
from apps.tickets import services as tservices
from apps.vendors.models import Vendor
from tests.test_phase7 import S, User, World, make_user, new_ticket

migration = importlib.import_module("apps.incidents.migrations.0003_vendor_user_incident_view")
updates_migration = importlib.import_module("apps.incidents.migrations.0004_vendor_user_post_updates")


class VendorUserIncidentViewTests(World):
    def setUp(self):
        super().setUp()
        self.other_vendor = Vendor.objects.create(name="Other Systems Ltd", status="active")
        self.v2 = make_user("v2", "Vendor User", vendor=self.other_vendor)
        self.mine = self.declare(title="Billing export fails", vendor=self.acme, owner=self.sup, affected_service="Billing")
        self.theirs = self.declare(title="GIS map tiles missing", vendor=self.other_vendor, owner=self.sup2)
        self.internal = self.declare(title="Core switch reboot", severity="sev1", owner=self.tm)

    # ---------------------------------------------------------------- role
    def test_default_role_views_and_posts_updates_only(self):
        codes = set(Group.objects.get(name="Vendor User").permissions.filter(content_type__app_label="incidents")
                    .values_list("codename", flat=True))
        self.assertEqual(codes, {"view_incident", "view_incidentupdate", "add_incidentupdate"})
        for perm in ("add_incident", "change_incident", "assign_incident", "resolve_incident", "close_incident",
                     "reopen_incident", "link_ticket"):
            self.assertFalse(self.v1.has_perm(f"incidents.{perm}"), perm)
        self.assertIn("Incidents: views their vendor's incidents and posts updates on the timeline (no other changes).", ROLE_DESCRIPTIONS["Vendor User"])

    def test_migration_is_reversible(self):
        group = Group.objects.get(name="Vendor User")
        updates_migration.revoke(django_apps, connection.schema_editor())  # 0004 takes away posting only
        self.assertEqual(set(group.permissions.filter(content_type__app_label="incidents").values_list("codename", flat=True)),
                         {"view_incident", "view_incidentupdate"})
        migration.revoke(django_apps, connection.schema_editor())
        self.assertFalse(group.permissions.filter(content_type__app_label="incidents").exists())
        migration.grant(django_apps, connection.schema_editor())
        self.assertEqual(group.permissions.filter(content_type__app_label="incidents").count(), 2)
        updates_migration.grant(django_apps, connection.schema_editor())
        updates_migration.grant(django_apps, connection.schema_editor())  # running it twice changes nothing
        self.assertEqual(group.permissions.filter(content_type__app_label="incidents").count(), 3)
        for role in ("Vendor Manager", "Auditor"):  # stay read-only
            self.assertFalse(Group.objects.get(name=role).permissions.filter(codename="add_incidentupdate").exists(), role)
        # other roles untouched
        self.assertEqual(Group.objects.get(name="Requester").permissions.filter(content_type__app_label="incidents").count(), 0)

    # ---------------------------------------------------------------- what they see
    def test_only_their_vendors_incidents(self):
        self.assertEqual(list(services.visible_incidents(self.v1)), [self.mine])
        self.login("v1")
        r = self.client.get(reverse("incidents:incident_list"))
        self.assertEqual(r.status_code, 200)
        self.assertEqual([i.pk for i in r.context["incidents"]], [self.mine.pk])
        self.assertNotContains(r, "GIS map tiles missing")
        self.assertNotContains(r, "Core switch reboot")
        counts = {value: n for _, n, value in r.context["active_counts"]}
        self.assertEqual(counts, {"sev1": 0, "sev2": 1, "sev3": 0, "sev4": 0})  # the SEV1 internal incident is not counted
        self.assertEqual(self.client.get(reverse("incidents:incident_detail", args=[self.mine.pk])).status_code, 200)
        for hidden in (self.theirs, self.internal):
            self.assertEqual(self.client.get(reverse("incidents:incident_detail", args=[hidden.pk])).status_code, 404)

    def test_search_cannot_reach_other_incidents(self):
        self.login("v1")
        r = self.client.get(reverse("incidents:incident_list"), {"q": self.theirs.number})
        self.assertEqual(list(r.context["incidents"]), [])

    def test_filters_never_list_other_vendors_or_other_owners(self):
        self.login("v1")
        form = self.client.get(reverse("incidents:incident_list")).context["filter_form"]
        self.assertNotIn("vendor", form.fields)
        owners = {label for value, label in form.fields["owner"].choices if value not in ("", "me", "none")}
        self.assertEqual(len(owners), 1)  # only the owner of their vendor's incident (sup), not sup2 or tm
        self.assertTrue(any("sup" in label for label in owners))
        self.assertFalse(any("sup2" in label or label.startswith("tm") for label in owners))
        # an internal user still sees every owner
        self.login("aud")
        internal_owners = [v for v, _ in self.client.get(reverse("incidents:incident_list")).context["filter_form"].fields["owner"].choices
                           if v not in ("", "me", "none")]
        self.assertEqual(len(internal_owners), 3)

    def test_detail_page_offers_only_posting_an_update(self):
        self.login("v1")
        r = self.client.get(reverse("incidents:incident_detail", args=[self.mine.pk]))
        self.assertContains(r, "Billing export fails")
        for key in ("status_form", "assign_form", "link_form"):
            self.assertFalse(r.context.get(key), key)
        self.assertTrue(r.context["update_form"])
        self.assertFalse(r.context["can_take"])
        self.assertFalse(r.context["can_edit"])
        self.assertFalse(r.context["can_document"])
        for name in ("incident_edit", "incident_document"):
            self.assertEqual(self.client.get(reverse(f"incidents:{name}", args=[self.mine.pk])).status_code, 403, name)
        self.assertEqual(self.client.get(reverse("incidents:incident_create")).status_code, 403)
        self.assertNotContains(r, reverse("incidents:incident_create"))

    def test_every_other_change_is_refused(self):
        t = new_ticket(self.req)
        tservices.assign_ticket(ticket=t, actor=self.tm, assignee=self.v1, vendor=self.acme)
        posts = {
            "incident_assign": ({"owner": self.sup2.pk}, [self.mine.pk]),
            "incident_take": ({}, [self.mine.pk]),
            "incident_status": ({"status": "identified"}, [self.mine.pk]),
            "incident_link": ({"ticket_number": t.number}, [self.mine.pk]),
            "incident_unlink": ({}, [self.mine.pk, t.pk]),
            "ticket_link_incident": ({"incident": self.mine.pk}, [t.pk]),
        }
        self.login("v1")
        before = (Incident.objects.get(pk=self.mine.pk).status, self.mine.updates.count(), self.mine.ticket_links.count())
        for name, (data, args) in posts.items():
            self.assertEqual(self.client.post(reverse(f"incidents:{name}", args=args), data).status_code, 403, name)
        self.mine.refresh_from_db()
        self.assertEqual((self.mine.status, self.mine.updates.count(), self.mine.ticket_links.count()), before)
        self.assertEqual(services.allowed_status_choices(self.v1, self.mine), [])

    def test_timeline_and_linked_tickets(self):
        own_ticket = new_ticket(self.req, "Export button greyed out")
        tservices.assign_ticket(ticket=own_ticket, actor=self.tm, assignee=self.v1, vendor=self.acme)
        internal_ticket = new_ticket(self.req, "Accounts team cannot export")
        services.link_ticket(incident=self.mine, ticket=own_ticket, actor=self.tm)
        services.link_ticket(incident=self.mine, ticket=internal_ticket, actor=self.tm)
        services.add_update(incident=self.mine, author=self.sup, message="Export job restarted; monitoring")
        self.login("v1")
        r = self.client.get(reverse("incidents:incident_detail", args=[self.mine.pk]))
        self.assertContains(r, "Export job restarted; monitoring")
        self.assertContains(r, "Export button greyed out")  # their ticket opens
        self.assertContains(r, reverse("tickets:ticket_detail", args=[own_ticket.pk]))
        self.assertNotContains(r, "Accounts team cannot export")  # a ticket they may not see shows no title and no link
        self.assertNotContains(r, reverse("tickets:ticket_detail", args=[internal_ticket.pk]))
        self.assertContains(r, "Restricted")

    # ---------------------------------------------------------------- other pages
    def test_sidebar_palette_and_dashboard(self):
        self.login("v1")
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertIn(reverse("incidents:incident_list"), html)
        self.assertNotIn(reverse("incidents:incident_create"), html)
        self.login("req")
        self.assertNotIn(reverse("incidents:incident_list"), self.client.get(reverse("dashboard:home")).content.decode())

    def test_ticket_page_shows_only_their_vendors_incidents(self):
        t = new_ticket(self.req, "Bills do not export")
        tservices.assign_ticket(ticket=t, actor=self.tm, assignee=self.v1, vendor=self.acme)
        services.link_ticket(incident=self.mine, ticket=t, actor=self.tm)
        services.link_ticket(incident=self.internal, ticket=t, actor=self.tm)
        self.login("v1")
        r = self.client.get(reverse("tickets:ticket_detail", args=[t.pk]))
        self.assertContains(r, self.mine.number)
        self.assertContains(r, reverse("incidents:incident_detail", args=[self.mine.pk]))
        self.assertNotContains(r, reverse("incidents:incident_detail", args=[self.internal.pk]))
        self.assertNotContains(r, "Core switch reboot")
        self.assertNotContains(r, reverse("incidents:incident_create"))  # no "Declare" for vendor users

    def test_write_article_from_their_incident(self):
        self.login("v1")
        page = self.client.get(reverse("kb:article_create"), {"incident": self.mine.pk})
        self.assertEqual(page.context["form"].initial.get("title"), "Billing export fails")
        hidden = self.client.get(reverse("kb:article_create"), {"incident": self.internal.pk})
        self.assertNotEqual(hidden.context["form"].initial.get("title"), "Core switch reboot")

    def test_notifications_only_for_their_vendors_incidents(self):
        Notification.objects.all().delete()
        services.change_status(incident=self.internal, actor=self.tm, new_status=S.IDENTIFIED)
        services.change_status(incident=self.mine, actor=self.sup, new_status=S.IDENTIFIED)
        self.assertTrue(Notification.objects.exists())  # the participants (owner, managers) were told
        # status changes reach the participants only; vendor users hear of assignments and staff updates (see below)
        self.assertEqual(Notification.objects.filter(recipient__in=[self.v1, self.v2]).count(), 0)
        self.assertFalse(services.can_view(self.v1, self.theirs))  # and could never be told about other vendors' incidents

    def test_custom_vendor_role_without_view_still_has_no_access(self):
        group = Group.objects.create(name="Vendor field engineer")
        group.permissions.add(Permission.objects.get(content_type__app_label="tickets", codename="view_ticket"))
        v3 = make_user("v3", vendor=self.acme)
        v3.groups.add(group)
        self.login("v3")
        self.assertEqual(self.client.get(reverse("incidents:incident_list")).status_code, 403)


class VendorUserPostUpdateTests(World):
    """Owner request 29 Dec 2026: vendor users reply (post updates) on the timeline of incidents assigned to their vendor."""

    def setUp(self):
        super().setUp()
        self.other_vendor = Vendor.objects.create(name="Other Systems Ltd", status="active")
        self.v2 = make_user("v2", "Vendor User", vendor=self.other_vendor)
        self.mine = self.declare(actor=self.tm, title="Billing export fails", vendor=self.acme, owner=self.sup)
        self.theirs = self.declare(title="GIS map tiles missing", vendor=self.other_vendor)
        self.internal = self.declare(title="Core switch reboot")
        Notification.objects.all().delete()

    def post(self, incident, message="We restarted the export job", **kw):
        return self.client.post(reverse("incidents:incident_update_add", args=[incident.pk]), {"message": message}, **kw)

    def talk(self, incident):
        return list(incident.updates.filter(kind="comment").values_list("author__username", "message"))

    def test_form_is_shown_and_the_update_appears_on_the_timeline(self):
        self.login("v1")
        page = self.client.get(reverse("incidents:incident_detail", args=[self.mine.pk]))
        self.assertContains(page, 'id="composer"')
        self.assertContains(page, reverse("incidents:incident_update_add", args=[self.mine.pk]))
        before = Incident.objects.get(pk=self.mine.pk)
        r = self.post(self.mine, "  We restarted <b>the</b> export job  ", follow=True)
        self.assertContains(r, "Update posted.")
        self.assertContains(r, "We restarted &lt;b&gt;the&lt;/b&gt; export job")  # shown as text, never as HTML
        self.assertEqual(self.talk(self.mine), [("v1", "We restarted <b>the</b> export job")])
        after = Incident.objects.get(pk=self.mine.pk)
        self.assertGreater(after.updated_at, before.updated_at)
        for field in ("status", "owner_id", "vendor_id", "severity", "title"):  # posting changes nothing else
            self.assertEqual(getattr(after, field), getattr(before, field), field)

    def test_staff_see_which_vendor_wrote_and_both_sides_can_talk(self):
        services.add_update(incident=self.mine, author=self.sup, message="Please check the export service")
        self.login("v1")
        self.post(self.mine, "Checked, service is back")
        self.login("sup")
        html = self.client.get(reverse("incidents:incident_detail", args=[self.mine.pk])).content.decode()
        messages = [m.split("</li>")[0] for m in html.split('<li class="tv-stream-msg"')[1:]]
        self.assertEqual(len(messages), 2)
        self.assertIn("Please check the export service", messages[0])
        self.assertNotIn("Acme Software", messages[0])  # staff carry no vendor name
        self.assertIn("Checked, service is back", messages[1])
        self.assertIn("Acme Software", messages[1])

    def test_owner_and_reporter_are_notified_without_the_text(self):
        self.login("v1")
        self.post(self.mine, "Server password is on the note")
        self.assertEqual(self.who_got(event_type="incident_update"), {"sup", "tm"})
        for n in Notification.objects.all():
            self.assertNotIn("password", n.title + n.message)
            self.assertEqual(n.link, reverse("incidents:incident_detail", args=[self.mine.pk]))

    def test_it_is_audited_without_the_text(self):
        self.login("v1")
        self.post(self.mine, "Confidential detail")
        entry = AuditLog.objects.filter(action=AuditAction.COMMENT, actor=self.v1).get()
        self.assertEqual(str(entry.object_id), str(self.mine.pk))
        self.assertNotIn("Confidential", str(entry.changes))

    def test_other_vendors_and_internal_incidents_stay_hidden(self):
        self.login("v1")
        for hidden in (self.theirs, self.internal):
            self.assertEqual(self.post(hidden).status_code, 404)
            self.assertEqual(self.talk(hidden), [])

    def test_get_and_signed_out_are_refused(self):
        url = reverse("incidents:incident_update_add", args=[self.mine.pk])
        self.assertEqual(self.client.post(url, {"message": "x"}).status_code, 302)  # to the sign-in page
        self.login("v1")
        self.assertEqual(self.client.get(url).status_code, 405)
        self.assertEqual(self.talk(self.mine), [])

    def test_empty_and_too_long_updates_are_refused(self):
        self.login("v1")
        for text in ("", "   ", "x" * 5001):
            self.assertNotContains(self.post(self.mine, text, follow=True), "Update posted.")
        self.assertEqual(self.talk(self.mine), [])
        self.post(self.mine, "x" * 5000)
        self.assertEqual(len(self.talk(self.mine)), 1)

    def test_resolved_accepts_updates_closed_does_not(self):
        services.change_status(incident=self.mine, actor=self.tm, new_status=S.RESOLVED, resolution_notes="Restarted")
        self.login("v1")
        self.post(self.mine, "Confirmed from our side")
        self.assertEqual(self.talk(self.mine), [("v1", "Confirmed from our side")])
        services.change_status(incident=self.mine, actor=self.tm, new_status=S.CLOSED, root_cause="Memory leak")
        page = self.client.get(reverse("incidents:incident_detail", args=[self.mine.pk]))
        self.assertNotContains(page, 'id="composer"')
        self.assertContains(self.post(self.mine, "One more thing", follow=True), "This incident is closed")
        self.assertEqual(len(self.talk(self.mine)), 1)

    def test_incident_moved_to_another_vendor(self):
        self.login("v1")
        self.assertEqual(self.client.get(reverse("incidents:incident_detail", args=[self.mine.pk])).status_code, 200)
        services.assign_incident(incident=self.mine, actor=self.tm, owner=self.sup, vendor=self.other_vendor)
        self.assertEqual(self.post(self.mine).status_code, 404)
        self.login("v2")
        self.assertEqual(self.post(self.mine, "We take over").status_code, 302)
        self.assertEqual(self.talk(self.mine), [("v2", "We take over")])

    def test_moved_in_the_moment_of_posting(self):
        """The service checks the vendor again under the lock; the page then leads to the list, not to a 404."""
        stale = Incident.objects.get(pk=self.mine.pk)
        services.assign_incident(incident=self.mine, actor=self.tm, owner=self.sup, vendor=None)
        with self.assertRaisesMessage(ValidationError, "no longer assigned to your organisation"):
            services.add_update(incident=stale, author=self.v1, message="late")
        self.login("v1")
        with mock.patch("apps.incidents.views._get_incident", return_value=stale):
            r = self.post(self.mine, "late", follow=True)
        self.assertRedirects(r, reverse("incidents:incident_list"))
        self.assertContains(r, "no longer assigned to your organisation")
        self.assertEqual(self.talk(self.mine), [])
        self.assertFalse(IncidentUpdate.objects.filter(message="late").exists())

    def test_custom_vendor_role_follows_its_permissions(self):
        group = Group.objects.create(name="Vendor observer")
        perms = Permission.objects.filter(content_type__app_label="incidents")
        group.permissions.add(*perms.filter(codename__in=["view_incident", "view_incidentupdate"]))
        make_user("v3", vendor=self.acme).groups.add(group)
        self.login("v3")
        self.assertNotContains(self.client.get(reverse("incidents:incident_detail", args=[self.mine.pk])), 'id="composer"')
        self.assertEqual(self.post(self.mine).status_code, 403)
        group.permissions.add(perms.get(codename="add_incidentupdate"))
        self.assertEqual(self.post(self.mine).status_code, 302)
        self.assertEqual(len(self.talk(self.mine)), 1)

    def test_vendor_names_cost_no_query_per_update(self):
        def queries():
            with CaptureQueriesContext(connection) as ctx:
                self.client.get(reverse("incidents:incident_detail", args=[self.mine.pk]))
            return len(ctx)
        services.add_update(incident=self.mine, author=self.v1, message="one")
        self.login("tm")
        queries()
        first = queries()
        for i in range(5):
            services.add_update(incident=self.mine, author=make_user(f"w{i}", "Vendor User", vendor=self.acme), message="more")
        self.assertEqual(queries(), first)


class VendorUserIncidentNotificationTests(World):
    """Owner request 29 Dec 2026: vendor users are told when an incident is assigned to their vendor and when
    organisation staff post an update on it (same pattern as tickets)."""

    def setUp(self):
        super().setUp()
        self.other_vendor = Vendor.objects.create(name="Other Systems Ltd", status="active")
        self.v1b = make_user("v1b", "Vendor User", vendor=self.acme)
        self.v2 = make_user("v2", "Vendor User", vendor=self.other_vendor)
        self.gone = make_user("gone", "Vendor User", vendor=self.acme, is_active=False)
        self.norole = make_user("norole", vendor=self.acme)  # may not open incidents
        self.vendor_side = {"v1", "v1b", "v2", "gone", "norole"}

    def vendor_got(self, **kw):
        return self.who_got(**kw) & self.vendor_side

    def make(self, **kw):
        incident = self.declare(actor=self.tm, title="Billing export fails", owner=self.sup, **kw)
        Notification.objects.all().delete()
        return incident

    def test_declared_with_a_vendor(self):
        i = self.declare(actor=self.tm, title="Billing export fails", vendor=self.acme)
        self.assertEqual(self.vendor_got(), {"v1", "v1b"})
        n = self.notes(self.v1).get()
        self.assertEqual((n.event_type, n.title, n.link, n.actor),
                         ("incident_assigned", f"{i.number} assigned to Acme Software", f"/incidents/{i.pk}/", self.tm))
        self.assertIn("Billing export fails", n.message)
        self.assertNotIn(i.description, n.message)

    def test_major_incident_gives_vendor_users_one_notice_only(self):
        self.declare(actor=self.tm, severity="sev1", vendor=self.acme)
        self.assertEqual(self.notes(self.v1).count(), 1)
        self.assertEqual(self.who_got(event_type="incident_declared"), {"adm", "sup", "sup2"})  # staff alert unchanged

    def test_without_a_vendor_no_vendor_user_is_told(self):
        i = self.declare(actor=self.tm)
        services.add_update(incident=i, author=self.sup, message="internal")
        self.assertEqual(self.vendor_got(), set())

    def test_vendor_set_changed_and_removed(self):
        i = self.make()
        services.assign_incident(incident=i, actor=self.tm, owner=self.sup, vendor=self.acme)
        self.assertEqual(self.who_got(), {"v1", "v1b"})  # the unchanged owner is not told again
        Notification.objects.all().delete()
        services.assign_incident(incident=i, actor=self.tm, owner=self.sup2, vendor=self.acme)  # other owner, same vendor
        self.assertEqual(self.who_got(), {"sup", "sup2"})
        Notification.objects.all().delete()
        services.assign_incident(incident=i, actor=self.tm, owner=self.sup2, vendor=self.other_vendor)
        self.assertEqual(self.who_got(), {"v2"})  # the former vendor can no longer open it and hears nothing
        Notification.objects.all().delete()
        services.assign_incident(incident=i, actor=self.tm, owner=self.sup2, vendor=None)
        self.assertEqual(self.who_got(), set())

    def test_staff_update_reaches_the_vendor_without_the_text(self):
        i = self.make(vendor=self.acme)
        services.add_update(incident=i, author=self.sup, message="Server password is 12345")
        self.assertEqual(self.who_got(event_type="incident_update"), {"tm", "v1", "v1b"})  # reporter and vendor, not the author
        n = self.notes(self.v1).get()
        self.assertEqual((n.title, n.link), (f"{i.number}: new update", f"/incidents/{i.pk}/"))
        self.assertNotIn("password", n.title + n.message)
        self.login("v1")
        self.assertEqual(self.client.get(n.link).status_code, 200)
        self.assertContains(self.client.get(reverse("notifications:list")), n.title)

    def test_vendor_update_reaches_staff_not_colleagues(self):
        i = self.make(vendor=self.acme)
        services.add_update(incident=i, author=self.v1, message="Checked")
        self.assertEqual(self.who_got(), {"tm", "sup"})

    def test_after_a_move_only_the_new_vendor_hears_of_updates(self):
        i = self.make(vendor=self.acme)
        services.assign_incident(incident=i, actor=self.tm, owner=self.sup, vendor=self.other_vendor)
        Notification.objects.all().delete()
        services.add_update(incident=i, author=self.sup, message="news")
        self.assertEqual(self.vendor_got(), {"v2"})

    def test_status_changes_do_not_reach_the_vendor(self):
        i = self.make(vendor=self.acme)
        services.change_status(incident=i, actor=self.sup, new_status=S.IDENTIFIED)
        self.assertEqual(self.vendor_got(), set())

    def test_inactive_vendor_is_not_told(self):
        i = self.make(vendor=self.acme)
        Vendor.objects.filter(pk=self.acme.pk).update(status="inactive")
        services.add_update(incident=i, author=self.sup, message="news")
        self.assertEqual(self.vendor_got(), set())

    def test_viewers_match_can_view(self):
        i = self.make(vendor=self.acme)
        direct = make_user("direct", vendor=self.acme)
        direct.user_permissions.add(Permission.objects.get(content_type__app_label="incidents", codename="view_incident"))
        self.v1.user_permissions.add(Permission.objects.get(content_type__app_label="incidents", codename="view_incident"))
        make_user("root", vendor=self.acme, is_superuser=True)
        expected = {u.username for u in User.objects.filter(is_active=True, vendor__isnull=False) if services.can_view(u, i)}
        self.assertEqual(sorted(services.vendor_viewers(i).values_list("username", flat=True)), sorted(expected))
        self.assertEqual(expected, {"v1", "v1b", "direct", "root"})

    def test_vendor_reporter_gets_one_notice(self):
        """A vendor custom role may declare incidents: its reporter is also a vendor user - still one notification."""
        i = self.declare(actor=self.v1, vendor=self.acme)
        Notification.objects.all().delete()
        services.add_update(incident=i, author=self.sup, message="news")
        self.assertEqual(self.notes(self.v1).count(), 1)

    def test_email_and_the_about_incidents_switch(self):
        i = self.make(vendor=self.acme)
        NotificationPreference.objects.create(user=self.v1b, email_incidents=False)
        with self.captureOnCommitCallbacks(execute=True):
            services.add_update(incident=i, author=self.sup, message="Secret detail")
        mails = {m.to[0]: m for m in mail.outbox}
        self.assertEqual(set(mails), {"tm@example.test", "v1@example.test"})
        self.assertIn(f"/incidents/{i.pk}/", mails["v1@example.test"].body)
        self.assertNotIn("Secret detail", mails["v1@example.test"].body)
        self.assertEqual(self.notes(self.v1b).get().email_status, "skipped")  # the bell still shows it

    def test_cost_does_not_grow_with_the_vendors_staff(self):
        i = self.make(vendor=self.acme)

        def queries():
            with CaptureQueriesContext(connection) as ctx:
                services.add_update(incident=i, author=self.sup, message="news")
            return len(ctx)
        queries()
        first = queries()
        for n in range(8):
            make_user(f"w{n}", "Vendor User", vendor=self.acme)
        self.assertEqual(queries(), first)
        self.assertEqual(self.vendor_got(), {"v1", "v1b"})
        self.assertEqual(self.notes(User.objects.get(username="w7")).count(), 1)
