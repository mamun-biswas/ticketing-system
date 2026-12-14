from datetime import timedelta
from io import StringIO
from smtplib import SMTPException
from unittest import mock

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.audit_logs.models import AuditLog
from apps.notifications import services as nservices
from apps.notifications.models import EventType, Notification, NotificationPreference
from apps.tickets import services
from apps.tickets.models import Category, Ticket
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"
S = Ticket.Status


def make_user(username, role=None, email="auto", **kw):
    email = f"{username}@example.test" if email == "auto" else email
    user = User.objects.create_user(username, email=email, password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


def cat(name="Software issue"):
    return Category.objects.get(name=name, parent__isnull=True)


def new_ticket(requester, actor=None, title="Reports fail to print", **kw):
    return services.create_ticket(actor=actor or requester, requester=requester, title=title,
                                  description="Details of the problem", category=cat(), **kw)


def notes(user, **kw):
    return Notification.objects.filter(recipient=user, **kw)


class World(TestCase):
    """Shared cast of users for the trigger tests."""

    def setUp(self):
        self.acme = Vendor.objects.create(name="Acme Software", status="active")
        self.other = Vendor.objects.create(name="Other Co", status="active")
        self.tm, self.adm = make_user("tm", "Ticket Manager"), make_user("adm", "System Administrator")
        self.sup, self.sup2 = make_user("sup", "Support Staff"), make_user("sup2", "Support Staff")
        self.req, self.aud = make_user("req", "Requester"), make_user("aud", "Auditor")
        self.vm = make_user("vm", "Vendor Manager")
        self.v1, self.v1b = make_user("v1", "Vendor User", vendor=self.acme), make_user("v1b", "Vendor User", vendor=self.acme)
        self.v2 = make_user("v2", "Vendor User", vendor=self.other)
        Notification.objects.all().delete()

    def everyone_with_notes(self):
        return {u.username for u in User.objects.all() if notes(u).exists()}


# =========================================================== notify service + email
class NotifyServiceTests(World):
    def test_one_notification_per_distinct_active_recipient_never_the_actor(self):
        gone = make_user("gone", "Requester", is_active=False)
        out = nservices.notify(recipients=[self.req, self.req, self.tm, self.sup, gone, None], event_type=EventType.OTHER,
                               title="Hello", message="World", link="/tickets/", actor=self.sup)
        self.assertEqual({n.recipient.username for n in out}, {"req", "tm"})
        n = notes(self.req).get()
        self.assertEqual((n.title, n.message, n.link, n.actor, n.is_read), ("Hello", "World", "/tickets/", self.sup, False))

    def test_target_is_recorded(self):
        t = new_ticket(self.req)
        n = nservices.notify(recipients=[self.tm], event_type=EventType.OTHER, title="x", target=t)[0]
        self.assertEqual((n.content_type.model, n.object_id), ("ticket", str(t.pk)))

    def test_long_text_is_truncated(self):
        n = nservices.notify(recipients=[self.tm], event_type=EventType.OTHER, title="T" * 500, message="M" * 900)[0]
        self.assertEqual((len(n.title), len(n.message)), (200, 500))

    def test_links_must_be_relative_to_this_application(self):
        for bad in ["//evil.example/x", "http://evil.example/", "javascript:alert(1)", "\\\\evil", "tickets/1/"]:
            self.assertEqual(nservices.safe_link(bad), "", bad)
        self.assertEqual(nservices.safe_link("/tickets/1/"), "/tickets/1/")
        n = nservices.notify(recipients=[self.tm], event_type=EventType.OTHER, title="x", link="//evil.example/")[0]
        self.assertEqual(n.link, "")

    def test_email_status_follows_address_and_preferences(self):
        noaddr = make_user("noaddr", "Requester", email="")
        off = make_user("off", "Requester")
        NotificationPreference.objects.create(user=off, email_enabled=False)
        out = {n.recipient.username: n.email_status for n in nservices.notify(
            recipients=[self.tm, noaddr, off], event_type=EventType.TICKET_STATUS, title="x")}
        self.assertEqual(out, {"tm": "pending", "noaddr": "skipped", "off": "skipped"})

    def test_each_event_type_uses_its_own_switch(self):
        mapping = {EventType.TICKET_CREATED: "email_new_tickets", EventType.TICKET_ASSIGNED: "email_assigned",
                   EventType.TICKET_UNASSIGNED: "email_assigned", EventType.TICKET_STATUS: "email_status",
                   EventType.TICKET_REOPENED: "email_status", EventType.TICKET_COMMENT: "email_comments"}
        for event, field in mapping.items():
            pref = NotificationPreference.objects.update_or_create(user=self.tm, defaults={f: True for f in mapping.values()})[0]
            setattr(pref, field, False)
            pref.save()
            fresh = User.objects.get(pk=self.tm.pk)  # as in a real request: user loaded after the setting changed
            self.assertFalse(nservices.wants_email(fresh, event), event)
            others = [e for e, f in mapping.items() if f != field]
            self.assertTrue(all(nservices.wants_email(fresh, e) for e in others), event)
        self.assertTrue(nservices.wants_email(self.sup, EventType.OTHER))  # unknown kinds follow the master switch

    def test_no_saved_preference_means_everything_on(self):
        pref = nservices.get_preference(self.tm)
        self.assertIsNone(pref.pk)
        self.assertTrue(all([pref.email_enabled, pref.email_assigned, pref.email_status, pref.email_comments, pref.email_new_tickets]))


@override_settings(SITE_URL="https://desk.example.test", DEFAULT_FROM_EMAIL="Desk <desk@example.test>")
class EmailDeliveryTests(World):
    def test_email_is_sent_after_commit_and_recorded(self):
        with self.captureOnCommitCallbacks(execute=False) as callbacks:
            n = nservices.notify(recipients=[self.tm], event_type=EventType.TICKET_ASSIGNED, title="TKT-1 assigned to you",
                                 message="Sup assigned you “Reports fail”.", link="/tickets/7/")[0]
        self.assertEqual((len(mail.outbox), notes(self.tm).get().email_status), (0, "pending"))  # nothing before commit
        for cb in callbacks:
            cb()
        n.refresh_from_db()
        self.assertEqual(len(mail.outbox), 1)
        msg = mail.outbox[0]
        self.assertEqual((msg.to, msg.from_email, msg.subject), (["tm@example.test"], "Desk <desk@example.test>", "[Titas Gas Ticketing] TKT-1 assigned to you"))
        self.assertIn("https://desk.example.test/tickets/7/", msg.body)
        self.assertIn("https://desk.example.test/notifications/settings/", msg.body)
        self.assertIn("Sup assigned you “Reports fail”.", msg.body)
        self.assertEqual((n.email_status, n.email_attempts, n.email_error), ("sent", 1, ""))
        self.assertIsNotNone(n.email_sent_at)

    def test_body_is_plain_text_not_html_escaped(self):
        with self.captureOnCommitCallbacks(execute=True):
            nservices.notify(recipients=[self.tm], event_type=EventType.OTHER, title="a", message="R&D <team> & co")
        self.assertIn("R&D <team> & co", mail.outbox[0].body)

    def test_subject_cannot_contain_line_breaks(self):
        with self.captureOnCommitCallbacks(execute=True):
            nservices.notify(recipients=[self.tm], event_type=EventType.OTHER, title="Line one\r\nBcc: attacker@evil.test")
        self.assertNotIn("\n", mail.outbox[0].subject)
        self.assertNotIn("\r", mail.outbox[0].subject)
        self.assertEqual(mail.outbox[0].bcc, [])

    def test_smtp_failure_is_recorded_and_never_raised(self):
        with mock.patch("apps.notifications.services.send_mail", side_effect=SMTPException("server down")):
            with self.captureOnCommitCallbacks(execute=True):
                nservices.notify(recipients=[self.tm], event_type=EventType.OTHER, title="x")
        n = notes(self.tm).get()
        self.assertEqual((n.email_status, n.email_attempts), ("failed", 1))
        self.assertIn("SMTPException", n.email_error)
        self.assertTrue(len(n.email_error) <= 255)
        self.assertEqual(notes(self.tm).count(), 1)  # in-app notification is unaffected

    def test_failed_and_pending_emails_are_retried_up_to_the_limit(self):
        with mock.patch("apps.notifications.services.send_mail", side_effect=SMTPException("down")):
            with self.captureOnCommitCallbacks(execute=True):
                nservices.notify(recipients=[self.tm, self.sup], event_type=EventType.OTHER, title="x")
        Notification.objects.filter(recipient=self.sup).update(email_attempts=5)  # exhausted
        out = StringIO()
        call_command("send_pending_notifications", stdout=out)
        self.assertIn("1 email(s) tried, 1 sent", out.getvalue())
        self.assertEqual([m.to[0] for m in mail.outbox], ["tm@example.test"])
        self.assertEqual(notes(self.tm).get().email_status, "sent")
        self.assertEqual(notes(self.sup).get().email_status, "failed")
        call_command("send_pending_notifications", "--max-attempts", "9", stdout=out)
        self.assertEqual(notes(self.sup).get().email_status, "sent")

    def test_already_sent_emails_are_not_sent_twice(self):
        with self.captureOnCommitCallbacks(execute=True):
            nservices.notify(recipients=[self.tm], event_type=EventType.OTHER, title="x")
        nservices.send_pending()
        nservices.send_emails([notes(self.tm).get().pk])
        self.assertEqual(len(mail.outbox), 1)

    def test_skipped_notifications_send_no_email(self):
        make_user("quiet", "Requester", email="")
        with self.captureOnCommitCallbacks(execute=True):
            nservices.notify(recipients=[User.objects.get(username="quiet")], event_type=EventType.OTHER, title="x")
        self.assertEqual(len(mail.outbox), 0)


# =========================================================== triggers from ticket actions
class TicketEventTests(World):
    def test_new_ticket_notifies_those_who_assign_not_the_requester(self):
        t = new_ticket(self.req)
        self.assertEqual(self.everyone_with_notes(), {"tm", "adm"})
        n = notes(self.tm).get()
        self.assertEqual((n.event_type, n.title, n.link, n.actor), ("ticket_created", f"New ticket {t.number}", f"/tickets/{t.pk}/", self.req))
        self.assertIn("Reports fail to print", n.message)
        self.assertIn("Medium priority", n.message)

    def test_ticket_raised_on_behalf_also_tells_the_requester(self):
        new_ticket(self.req, actor=self.sup)
        self.assertEqual(self.everyone_with_notes(), {"tm", "adm", "req"})
        self.assertIn("on your behalf", notes(self.req).get().message)
        self.assertEqual(notes(self.sup).count(), 0)

    def test_assignment_notifies_assignee_requester_and_vendor_users(self):
        t = new_ticket(self.req)
        Notification.objects.all().delete()
        services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=self.acme)
        self.assertEqual(self.everyone_with_notes(), {"sup", "req", "v1", "v1b"})
        self.assertEqual(notes(self.sup).get().title, f"{t.number} assigned to you")
        self.assertIn("is being handled by", notes(self.req).get().message)
        self.assertEqual(notes(self.v1).get().title, f"{t.number} assigned to Acme Software")
        self.assertEqual(notes(self.v1).get().event_type, "ticket_assigned")
        self.assertEqual(notes(self.v2).count(), 0)  # other vendor hears nothing
        self.assertEqual(notes(self.tm).count(), 0)  # actor

    def test_auto_open_on_assignment_sends_no_separate_status_notification(self):
        t = new_ticket(self.req)
        Notification.objects.all().delete()
        services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=None)
        self.assertEqual(set(Notification.objects.values_list("event_type", flat=True)), {"ticket_assigned"})

    def test_reassignment_tells_old_and_new_assignee(self):
        t = new_ticket(self.req)
        services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=None)
        Notification.objects.all().delete()
        services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup2, vendor=None)
        self.assertEqual(notes(self.sup2).get().event_type, "ticket_assigned")
        self.assertEqual(notes(self.sup).get().event_type, "ticket_unassigned")
        self.assertEqual(notes(self.req).count(), 1)

    def test_taking_a_ticket_does_not_notify_yourself(self):
        t = new_ticket(self.req)
        Notification.objects.all().delete()
        services.assign_ticket(ticket=t, actor=self.sup, assignee=self.sup, vendor=None, check_assignable=False)
        self.assertEqual(self.everyone_with_notes(), {"req"})

    def test_unchanged_vendor_is_not_renotified(self):
        t = new_ticket(self.req)
        services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=self.acme)
        Notification.objects.all().delete()
        services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup2, vendor=self.acme)
        self.assertEqual(notes(self.v1).count(), 0)

    def test_status_change_notifies_participants_except_actor(self):
        t = new_ticket(self.req)
        services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=self.acme)
        Notification.objects.all().delete()
        services.change_status(ticket=t, actor=self.sup, new_status=S.RESOLVED, resolution="Restarted the service")
        self.assertEqual(self.everyone_with_notes(), {"req", "v1", "v1b"})
        n = notes(self.req).get()
        self.assertEqual((n.event_type, n.title), ("ticket_status", f"{t.number}: resolved"))
        self.assertIn("from open to resolved", n.message)
        self.assertNotIn("Restarted the service", n.message)  # resolution text is not copied

    def test_reopen_uses_its_own_event_and_reaches_assignee_and_vendor(self):
        t = new_ticket(self.req)
        services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=self.acme)
        services.change_status(ticket=t, actor=self.sup, new_status=S.CLOSED, resolution="Done")
        Notification.objects.all().delete()
        services.change_status(ticket=t, actor=self.req, new_status=S.REOPENED, reason="Still broken")
        self.assertEqual(self.everyone_with_notes(), {"sup", "v1", "v1b"})
        self.assertEqual(set(Notification.objects.values_list("event_type", flat=True)), {"ticket_reopened"})
        self.assertNotIn("Still broken", " ".join(Notification.objects.values_list("message", flat=True)))

    def test_public_comment_notifies_participants_without_the_text(self):
        t = new_ticket(self.req)
        services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=self.acme)
        Notification.objects.all().delete()
        services.add_comment(ticket=t, author=self.sup, body="The customer password is Hunter2!")
        self.assertEqual(self.everyone_with_notes(), {"req", "v1", "v1b"})
        for n in Notification.objects.all():
            self.assertNotIn("Hunter2", n.title + n.message)
            self.assertEqual(n.event_type, "ticket_comment")

    def test_vendor_user_comment_reaches_requester_assignee_and_colleagues(self):
        t = new_ticket(self.req)
        services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=self.acme)
        Notification.objects.all().delete()
        services.add_comment(ticket=t, author=self.v1, body="We are investigating")
        self.assertEqual(self.everyone_with_notes(), {"req", "sup", "v1b"})

    def test_internal_notes_only_reach_an_assignee_who_may_read_them(self):
        t = new_ticket(self.req)
        services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=self.acme)
        Notification.objects.all().delete()
        services.add_comment(ticket=t, author=self.tm, body="Escalate to Acme tomorrow", is_internal=True)
        self.assertEqual(self.everyone_with_notes(), {"sup"})
        self.assertEqual(notes(self.sup).get().title, f"{t.number}: internal note added")
        # an assignee without the internal-note permission is not told
        Notification.objects.all().delete()
        limited = make_user("limited")
        group = Group.objects.create(name="Limited worker")
        group.permissions.add(*Permission.objects.filter(codename__in=["view_ticket", "change_ticket", "change_ticket_status"]))
        limited.groups.add(group)
        services.assign_ticket(ticket=t, actor=self.tm, assignee=limited, vendor=None)
        Notification.objects.all().delete()
        services.add_comment(ticket=t, author=self.tm, body="Secret", is_internal=True)
        self.assertEqual(self.everyone_with_notes(), set())

    def test_recipients_must_be_able_to_see_the_ticket(self):
        t = new_ticket(self.req)
        services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=self.acme)
        services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=self.other)  # Acme loses access
        Notification.objects.all().delete()
        services.change_status(ticket=t, actor=self.sup, new_status=S.IN_PROGRESS)
        self.assertEqual(self.everyone_with_notes(), {"req", "v2"})

    def test_inactive_users_are_skipped(self):
        t = new_ticket(self.req)
        services.assign_ticket(ticket=t, actor=self.tm, assignee=self.sup, vendor=None)
        User.objects.filter(pk=self.sup.pk).update(is_active=False)
        Notification.objects.all().delete()
        t = Ticket.objects.get(pk=t.pk)  # fresh load, as a request would do
        services.change_status(ticket=t, actor=self.tm, new_status=S.PENDING)
        self.assertEqual(self.everyone_with_notes(), {"req"})

    def test_nothing_is_sent_when_the_action_is_rejected(self):
        t = new_ticket(self.req)
        Notification.objects.all().delete()
        with self.assertRaises(ValidationError):
            services.change_status(ticket=t, actor=self.sup, new_status=S.RESOLVED)  # resolution missing
        with self.assertRaises(ValidationError):
            services.assign_ticket(ticket=t, actor=self.tm, assignee=self.req, vendor=None)  # requester cannot be assigned
        self.assertEqual(Notification.objects.count(), 0)

    def test_a_failing_notification_handler_never_breaks_the_ticket_action(self):
        t = new_ticket(self.req)
        Notification.objects.all().delete()
        with mock.patch("apps.notifications.receivers.notify", side_effect=RuntimeError("boom")):
            with self.assertLogs("apps.common.signals", level="ERROR") as logs:
                services.change_status(ticket=t, actor=self.sup, new_status=S.IN_PROGRESS)
        self.assertTrue(any("handler" in line for line in logs.output))
        t.refresh_from_db()
        self.assertEqual(t.status, S.IN_PROGRESS)
        self.assertEqual(AuditLog.objects.filter(action="status_change", object_id=str(t.pk)).count(), 1)
        self.assertEqual(Notification.objects.count(), 0)
        # and the next action still works normally
        services.add_comment(ticket=t, author=self.sup, body="hello")
        self.assertEqual(notes(self.req).count(), 1)

    def test_a_database_error_inside_a_handler_does_not_poison_the_transaction(self):
        t = new_ticket(self.req)

        def explode(**kwargs):
            Notification.objects.create(recipient=None, title="x")  # violates NOT NULL

        with mock.patch("apps.notifications.receivers.notify", side_effect=explode):
            with self.assertLogs("apps.common.signals", level="ERROR"):
                services.change_status(ticket=t, actor=self.sup, new_status=S.IN_PROGRESS)
        self.assertEqual(Ticket.objects.get(pk=t.pk).status, S.IN_PROGRESS)


# =========================================================== preferences
class PreferenceViewTests(World):
    def test_login_required(self):
        self.assertEqual(self.client.get(reverse("notifications:settings")).status_code, 302)

    def test_save_preferences_and_effect_on_email(self):
        self.client.login(username="tm", password=PW)
        page = self.client.get(reverse("notifications:settings"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "tm@example.test")
        r = self.client.post(reverse("notifications:settings"), {"email_enabled": "on", "email_assigned": "on", "email_comments": "on"})
        self.assertRedirects(r, reverse("notifications:settings"))
        pref = NotificationPreference.objects.get(user=self.tm)
        self.assertEqual((pref.email_enabled, pref.email_status, pref.email_new_tickets), (True, False, False))
        self.assertFalse(nservices.wants_email(self.tm, EventType.TICKET_STATUS))
        self.assertTrue(nservices.wants_email(self.tm, EventType.TICKET_ASSIGNED))
        log = AuditLog.objects.get(action="update", content_type__model="notificationpreference")
        self.assertEqual(log.actor, self.tm)
        self.assertEqual(log.changes["email_status"], [True, False])
        self.assertEqual(NotificationPreference.objects.filter(user=self.sup).count(), 0)

    def test_switching_everything_off(self):
        self.client.login(username="tm", password=PW)
        self.client.post(reverse("notifications:settings"), {})
        pref = NotificationPreference.objects.get(user=self.tm)
        self.assertFalse(any([pref.email_enabled, pref.email_assigned, pref.email_status, pref.email_comments, pref.email_new_tickets]))
        new_ticket(self.req)
        self.assertEqual(notes(self.tm).get().email_status, "skipped")  # still gets the in-app notification

    def test_warning_when_account_has_no_email(self):
        make_user("noaddr", "Requester", email="")
        self.client.login(username="noaddr", password=PW)
        self.assertContains(self.client.get(reverse("notifications:settings")), "no email address")

    def test_menu_links_present(self):
        self.client.login(username="tm", password=PW)
        html = self.client.get(reverse("dashboard:home")).content.decode()
        self.assertIn(reverse("notifications:list"), html)
        self.assertIn(reverse("notifications:settings"), html)


# =========================================================== list / read / bell
class NotificationPageTests(World):
    def setUp(self):
        super().setUp()
        self.t = new_ticket(self.req)
        Notification.objects.all().delete()

    def make(self, user, n=1, **kw):
        return [Notification.objects.create(recipient=user, title=f"Note {i}", message="m", link=kw.pop("link", f"/tickets/{self.t.pk}/"), **kw)
                for i in range(n)]

    def test_login_required_and_post_only_endpoints(self):
        n = self.make(self.tm)[0]
        for url in [reverse("notifications:list"), reverse("notifications:open", args=[n.pk])]:
            self.assertEqual(self.client.get(url).status_code, 302)
        self.client.login(username="tm", password=PW)
        self.assertEqual(self.client.get(reverse("notifications:read", args=[n.pk])).status_code, 405)
        self.assertEqual(self.client.get(reverse("notifications:read_all")).status_code, 405)

    def test_list_shows_only_own_notifications(self):
        self.make(self.tm, 2)
        self.make(self.sup, 3)
        self.client.login(username="tm", password=PW)
        r = self.client.get(reverse("notifications:list"))
        self.assertEqual(len(r.context["notifications"]), 2)
        self.assertEqual(r.context["unread_total"], 2)

    def test_unread_filter_and_pagination(self):
        notes_ = self.make(self.tm, 25)
        nservices.mark_read(notes_[0])
        self.client.login(username="tm", password=PW)
        r = self.client.get(reverse("notifications:list"))
        self.assertEqual((len(r.context["notifications"]), r.context["paginator"].count), (20, 25))
        self.assertEqual(len(self.client.get(reverse("notifications:list"), {"page": 2}).context["notifications"]), 5)
        r = self.client.get(reverse("notifications:list"), {"unread": "1"})
        self.assertEqual(r.context["paginator"].count, 24)
        self.assertTrue(all(not n.is_read for n in r.context["notifications"]))

    def test_empty_state(self):
        self.client.login(username="tm", password=PW)
        self.assertContains(self.client.get(reverse("notifications:list")), "You have no notifications")

    def test_mark_read_and_mark_all(self):
        a, b, c = self.make(self.tm, 3)
        other = self.make(self.sup)[0]
        self.client.login(username="tm", password=PW)
        r = self.client.post(reverse("notifications:read", args=[a.pk]))
        self.assertRedirects(r, reverse("notifications:list"))
        a.refresh_from_db()
        self.assertTrue(a.is_read)
        self.assertIsNotNone(a.read_at)
        self.client.post(reverse("notifications:read_all"))
        self.assertEqual(notes(self.tm, is_read=False).count(), 0)
        other.refresh_from_db()
        self.assertFalse(other.is_read)  # someone else's notification untouched
        r = self.client.post(reverse("notifications:read_all"), follow=True)
        self.assertContains(r, "Nothing to mark as read")

    def test_cannot_touch_other_users_notifications(self):
        n = self.make(self.sup)[0]
        self.client.login(username="tm", password=PW)
        self.assertEqual(self.client.get(reverse("notifications:open", args=[n.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("notifications:read", args=[n.pk])).status_code, 404)
        n.refresh_from_db()
        self.assertFalse(n.is_read)

    def test_open_marks_read_and_redirects_to_target(self):
        n = self.make(self.tm)[0]
        self.client.login(username="tm", password=PW)
        r = self.client.get(reverse("notifications:open", args=[n.pk]))
        self.assertRedirects(r, reverse("tickets:ticket_detail", args=[self.t.pk]))
        n.refresh_from_db()
        self.assertTrue(n.is_read)

    def test_open_never_redirects_to_other_sites(self):
        self.client.login(username="tm", password=PW)
        for bad in ["//evil.example/", "http://evil.example/", "javascript:alert(1)", ""]:
            n = Notification.objects.create(recipient=self.tm, title="x", link=bad)
            r = self.client.get(reverse("notifications:open", args=[n.pk]))
            self.assertRedirects(r, reverse("notifications:list"), msg_prefix=bad)

    def test_bell_badge(self):
        self.client.login(username="tm", password=PW)
        self.assertNotIn("rounded-pill", self.client.get(reverse("dashboard:home")).content.decode())
        self.make(self.tm, 3)
        self.make(self.sup, 7)
        html = self.client.get(reverse("dashboard:home")).content.decode()
        # WCAG 2.5.3 fix (Dec 2026): visible count + visually-hidden words instead of an aria-label "(3 unread)".
        self.assertIn('<span class="tv-count">3</span><span class="visually-hidden"> unread</span>', html)
        self.assertEqual(self.client.get(reverse("dashboard:home")).context["unread_notifications"], 3)
        self.make(self.tm, 120)
        self.assertIn("99+", self.client.get(reverse("dashboard:home")).content.decode())

    def test_login_page_has_no_bell(self):
        anon = self.client_class()
        self.assertNotIn("unread_notifications", anon.get(reverse("accounts:login")).context)

    def test_vendor_user_and_requester_can_use_their_notifications(self):
        services.assign_ticket(ticket=self.t, actor=self.tm, assignee=self.sup, vendor=self.acme)
        for name in ("v1", "req", "sup"):
            self.client.login(username=name, password=PW)
            r = self.client.get(reverse("notifications:list"))
            self.assertEqual(r.status_code, 200, name)
            first = r.context["notifications"][0]
            self.assertEqual(self.client.get(reverse("notifications:open", args=[first.pk])).status_code, 302)
            self.assertEqual(self.client.get(first.link).status_code, 200, name)  # link leads to a page they may open


# =========================================================== commands + admin
class CommandAndAdminTests(World):
    def test_purge_only_old_read_notifications(self):
        old_read = Notification.objects.create(recipient=self.tm, title="old read", is_read=True)
        old_unread = Notification.objects.create(recipient=self.tm, title="old unread")
        Notification.objects.create(recipient=self.tm, title="recent read", is_read=True)
        Notification.objects.filter(pk__in=[old_read.pk, old_unread.pk]).update(created_at=timezone.now() - timedelta(days=200))
        out = StringIO()
        call_command("purge_notifications", "--days", "90", stdout=out)
        self.assertIn("Deleted 1 read notification", out.getvalue())
        self.assertEqual(set(Notification.objects.values_list("title", flat=True)), {"old unread", "recent read"})

    def test_purge_rejects_nonsense_days(self):
        out, err = StringIO(), StringIO()
        Notification.objects.create(recipient=self.tm, title="keep", is_read=True)
        call_command("purge_notifications", "--days", "0", stdout=out, stderr=err)
        self.assertIn("at least 1", err.getvalue())
        self.assertEqual(Notification.objects.count(), 1)

    def test_admin_site_is_view_only(self):
        User.objects.create_superuser("root", "root@example.test", PW)
        Notification.objects.create(recipient=self.tm, title="x")
        self.client.login(username="root", password=PW)
        self.assertEqual(self.client.get(reverse("admin:notifications_notification_changelist")).status_code, 200)
        self.assertEqual(self.client.get(reverse("admin:notifications_notification_add")).status_code, 403)
        pk = Notification.objects.get().pk
        self.assertEqual(self.client.post(reverse("admin:notifications_notification_change", args=[pk]), {"title": "y"}).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:notifications_notificationpreference_changelist")).status_code, 200)

    def test_deleting_a_user_removes_their_notifications_only(self):
        Notification.objects.create(recipient=self.sup, title="a")
        Notification.objects.create(recipient=self.tm, title="b")
        self.sup.delete()
        self.assertEqual(list(Notification.objects.values_list("title", flat=True)), ["b"])


# =========================================================== end to end through the web pages
class EndToEndTests(World):
    def test_full_ticket_life_with_in_app_and_email_notifications(self):
        # requester raises a ticket -> managers are told (in-app + email)
        self.client.login(username="req", password=PW)
        cat_id = cat().pk
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("tickets:ticket_create"), {"title": "ERP posting error", "description": "Error 500", "category": cat_id})
        t = Ticket.objects.get()
        self.assertEqual(self.everyone_with_notes(), {"tm", "adm"})
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ["adm@example.test", "tm@example.test"])
        mail.outbox.clear()

        # manager assigns to staff + vendor
        mgr = self.client_class()
        mgr.login(username="tm", password=PW)
        with self.captureOnCommitCallbacks(execute=True):
            mgr.post(reverse("tickets:ticket_assign", args=[t.pk]), {"assignee": self.sup.pk, "vendor": self.acme.pk})
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ["req@example.test", "sup@example.test", "v1@example.test", "v1b@example.test"])
        mail.outbox.clear()

        # vendor user sees the bell, opens the notification, comments and resolves
        vend = self.client_class()
        vend.login(username="v1", password=PW)
        home = vend.get(reverse("dashboard:home"))
        self.assertEqual(home.context["unread_notifications"], 1)
        n = notes(self.v1).get()
        self.assertEqual(vend.get(reverse("notifications:open", args=[n.pk]), follow=True).status_code, 200)
        self.assertEqual(vend.get(reverse("dashboard:home")).context["unread_notifications"], 0)
        with self.captureOnCommitCallbacks(execute=True):
            vend.post(reverse("tickets:ticket_comment", args=[t.pk]), {"body": "Root cause found"})
            vend.post(reverse("tickets:ticket_status", args=[t.pk]), {"status": "resolved", "resolution": "Hotfix deployed"})
        self.assertEqual(sorted(set(m.to[0] for m in mail.outbox)), ["req@example.test", "sup@example.test", "v1b@example.test"])
        self.assertTrue(all("Root cause found" not in m.body and "Hotfix deployed" not in m.body for m in mail.outbox))
        self.assertEqual(notes(self.tm, event_type="ticket_status").count(), 0)  # manager is not a participant
        mail.outbox.clear()

        # requester is not happy and reopens -> assignee and vendor are told
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("tickets:ticket_status", args=[t.pk]), {"status": "reopened", "reason": "Still failing"})
        self.assertEqual(sorted(set(m.to[0] for m in mail.outbox)), ["sup@example.test", "v1@example.test", "v1b@example.test"])
        self.assertEqual(notes(self.sup, event_type="ticket_reopened").count(), 1)

        # nobody else ever heard about this ticket
        self.assertEqual(notes(self.v2).count(), 0)
        self.assertEqual(notes(self.aud).count(), 0)
        self.assertEqual(notes(self.vm).count(), 0)

    def test_action_succeeds_even_if_the_mail_server_is_down(self):
        self.client.login(username="req", password=PW)
        with mock.patch("apps.notifications.services.send_mail", side_effect=SMTPException("down")):
            with self.captureOnCommitCallbacks(execute=True):
                r = self.client.post(reverse("tickets:ticket_create"), {"title": "x", "description": "y", "category": cat().pk})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Ticket.objects.count(), 1)
        self.assertEqual(set(Notification.objects.values_list("email_status", flat=True)), {"failed"})
        self.assertEqual(notes(self.tm).count(), 1)
