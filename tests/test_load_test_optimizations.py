"""Optimizations approved after the load test of 15 Dec 2026 (owner approval 16 Dec 2026). Invented data only.

Item 1: `serve` connection settings (SERVER_CONNECTION_LIMIT / SERVER_CHANNEL_TIMEOUT) within what Waitress can handle.
Item 2: notification recipients' visibility checked without per-recipient queries - same recipients as before.
Item 3: e-mails sent over one mail-server connection per batch - same e-mails, no duplicates, failures isolated,
        retry policy unchanged.
"""
import io
import shutil
import smtplib
import tempfile
from contextlib import ExitStack
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext

from apps.notifications import receivers
from apps.notifications import services as notes
from apps.notifications.models import EmailStatus, Notification
from apps.operations.management.commands import serve as serve_command
from apps.tickets import services as ts
from apps.tickets.models import Ticket
from tests.test_phase6 import World, cat, make_user

User = get_user_model()


# ====================================================================== item 1
class ServeConnectionSettingsTests(TestCase):
    def run_serve(self, env=None, **options):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        err = io.StringIO()
        clean = {"SERVER_CONNECTION_LIMIT": "", "SERVER_CHANNEL_TIMEOUT": "", "WAITRESS_TRUSTED_PROXY": ""}
        with override_settings(DEBUG=False, STATIC_ROOT=tmp), mock.patch("waitress.serve") as serve, \
                mock.patch.dict("os.environ", dict(clean, **(env or {}))):
            call_command("serve", stdout=io.StringIO(), stderr=err, **options)
        return serve.call_args.kwargs, err.getvalue()

    def test_defaults_are_unchanged(self):
        kwargs, _ = self.run_serve()
        self.assertEqual((kwargs["connection_limit"], kwargs["channel_timeout"]), (100, 120))

    def test_environment_and_options(self):
        kwargs, _ = self.run_serve(env={"SERVER_CONNECTION_LIMIT": "300", "SERVER_CHANNEL_TIMEOUT": "60"})
        self.assertEqual((kwargs["connection_limit"], kwargs["channel_timeout"]), (300, 60))
        kwargs, _ = self.run_serve(connection_limit=250, channel_timeout=30)
        self.assertEqual((kwargs["connection_limit"], kwargs["channel_timeout"]), (250, 30))

    def test_limit_respects_what_waitress_can_handle_on_each_system(self):
        for platform, highest in (("linux", 900), ("win32", 450)):
            with self.subTest(platform), mock.patch.object(serve_command.sys, "platform", platform):
                self.assertEqual(serve_command.max_connection_limit(), highest)
                self.assertEqual(self.run_serve(connection_limit=highest)[0]["connection_limit"], highest)
                with self.assertRaisesMessage(CommandError, "IIS or nginx"):
                    self.run_serve(connection_limit=highest + 1)
        with self.assertRaisesMessage(CommandError, "between 1"):
            self.run_serve(connection_limit=0)
        with self.assertRaisesMessage(CommandError, "at least 1 second"):
            self.run_serve(channel_timeout=0)

    def test_warns_when_serving_other_computers_without_a_proxy(self):
        _, err = self.run_serve(host="0.0.0.0")
        self.assertIn("without IIS/nginx in front", err)
        _, err = self.run_serve(host="127.0.0.1")
        self.assertNotIn("without IIS/nginx", err)
        _, err = self.run_serve(host="0.0.0.0", env={"WAITRESS_TRUSTED_PROXY": "127.0.0.1"})
        self.assertNotIn("without IIS/nginx", err)


# ====================================================================== item 2
def previous_send(ticket, users, event_type, title, message, actor):
    """`receivers._send` before the change: one visibility query (and fresh permission lookups) per recipient."""
    visible = [u for u in users if u is not None and ts.visible_tickets(u).filter(pk=ticket.pk).exists()]
    return notes.notify(recipients=visible, event_type=event_type, title=title, message=message,
                        link=receivers._link(ticket), target=ticket, actor=actor)


class RecipientWorld(World):
    def setUp(self):
        super().setUp()
        self.sup2 = make_user("sup2", "Support Staff")
        self.gone = make_user("gone", "Ticket Manager")
        self.gone.is_active = False
        self.gone.save()
        self.boss = User.objects.create_superuser("boss", "boss@example.test", "Example-Pass-2030!")
        self.req2 = make_user("req2", "Requester")

    def snapshot(self):
        """Comparable across runs: database ids are replaced by the ticket's title (PostgreSQL does not roll back id
        sequences, so the same story gets different ids the second time)."""
        titles = dict(Ticket.objects.values_list("pk", "title"))

        def ticket_of(n):
            return titles.get(int(n.object_id)) if n.object_id.isdigit() else n.object_id

        return sorted((n.recipient.username, n.event_type, n.title, n.message,
                       n.link.replace(f"/{n.object_id}/", "/<id>/"), n.email_status, ticket_of(n))
                      for n in Notification.objects.select_related("recipient"))

    def run_story(self, *patches):
        """Create, assign (staff, then vendor), comment (public and internal), change status, approve a vendor ticket;
        return every notification produced, then undo everything."""
        sid = transaction.savepoint()
        try:
            with ExitStack() as stack:
                for patch in patches:
                    stack.enter_context(patch)
                t = ts.create_ticket(actor=self.sup, requester=self.req, title="Example fault", description="Details",
                                     category=cat())
                ts.assign_ticket(ticket=Ticket.objects.get(pk=t.pk), actor=self.tm, assignee=self.sup2, vendor=None)
                ts.add_comment(ticket=Ticket.objects.get(pk=t.pk), author=self.sup2, body="Looking into it.")
                ts.add_comment(ticket=Ticket.objects.get(pk=t.pk), author=self.sup2, body="Internal.", is_internal=True)
                ts.change_status(ticket=Ticket.objects.get(pk=t.pk), actor=self.sup2, new_status="in_progress")
                ts.assign_ticket(ticket=Ticket.objects.get(pk=t.pk), actor=self.tm, assignee=self.v1, vendor=self.acme)
                ts.add_comment(ticket=Ticket.objects.get(pk=t.pk), author=self.v1, body="Vendor reply.")
                vt = ts.create_ticket(actor=self.v2, requester=self.v2, title="Vendor raised", description="Details",
                                      category=cat())
                ts.approve_ticket(ticket=Ticket.objects.get(pk=vt.pk), actor=self.tm)
            return self.snapshot()
        finally:
            transaction.savepoint_rollback(sid)


class SameRecipientsTests(RecipientWorld):
    def test_every_event_reaches_exactly_the_same_people_as_before(self):
        before = self.run_story(mock.patch.object(receivers, "_send", side_effect=previous_send))
        after = self.run_story()
        self.assertEqual(after, before)
        self.assertGreater(len(after), 15)
        people = {row[0] for row in after}
        self.assertNotIn("gone", people)  # inactive
        self.assertNotIn("v2", {row[0] for row in after if row[3] and "Example fault" in row[3]})  # other vendor

    def test_users_who_can_see_equals_visible_tickets_for_every_person_and_ticket(self):
        tickets = [
            ts.create_ticket(actor=self.req, requester=self.req, title="Own", description="d", category=cat()),
            ts.create_ticket(actor=self.sup, requester=self.req2, title="For someone", description="d", category=cat()),
        ]
        ts.assign_ticket(ticket=Ticket.objects.get(pk=tickets[1].pk), actor=self.tm, assignee=self.v1, vendor=self.acme)
        tickets.append(ts.create_ticket(actor=self.v2, requester=self.v2, title="Vendor", description="d", category=cat()))
        people = list(User.objects.all())
        self.v1b.groups.clear()  # a vendor user without any role
        for ticket in Ticket.objects.filter(pk__in=[t.pk for t in tickets]):
            expected = [u for u in people if ts.visible_tickets(u).filter(pk=ticket.pk).exists()]
            with self.subTest(ticket=ticket.title):
                self.assertEqual([u.pk for u in ts.users_who_can_see(people + [None], ticket)], [u.pk for u in expected])
                self.assertEqual([u.pk for u in people if ts.can_see_ticket(u, ticket)], [u.pk for u in expected])


class NewTicketQueryTests(RecipientWorld):
    def create(self, actor, requester):
        with CaptureQueriesContext(connection) as ctx:
            t = ts.create_ticket(actor=actor, requester=requester, title="Count", description="d", category=cat())
        return len(ctx), Notification.objects.filter(object_id=str(t.pk)).count()

    def test_queries_do_not_grow_with_the_number_of_people_notified(self):
        self.create(self.req, self.req)  # first ticket of the year also creates the number counter
        few_queries, few_notes = self.create(self.req, self.req)
        for i in range(25):
            make_user(f"extra_tm{i}", "Ticket Manager")
        many_queries, many_notes = self.create(self.req, self.req)
        self.assertEqual(many_notes, few_notes + 25)
        self.assertEqual(many_queries, few_queries)

    def test_previous_method_grew_per_person(self):
        with mock.patch.object(receivers, "_send", side_effect=previous_send):
            self.create(self.req, self.req)
            few, _ = self.create(self.req, self.req)
            for i in range(10):
                make_user(f"more_tm{i}", "Ticket Manager")
            many, _ = self.create(self.req, self.req)
        self.assertGreaterEqual(many - few, 20)  # documents what the change removed (2+ queries per extra person)


# ====================================================================== item 3
class FakeMailServer:
    """Stands in for get_connection(): counts connections and messages; can refuse addresses or be unreachable."""

    def __init__(self, refuse=(), unreachable=False, drop_after=None):
        self.refuse, self.unreachable, self.drop_after = set(refuse), unreachable, drop_after
        self.opened, self.sent, self.connections = 0, [], []

    def __call__(self, **kwargs):
        server = self

        class Connection:
            def __init__(self):
                self.is_open, self.count = False, 0
                server.connections.append(self)

            def open(self):
                if self.is_open:
                    return False
                if server.unreachable:
                    raise ConnectionRefusedError(111, "Connection refused")
                self.is_open = True
                server.opened += 1
                return True

            def close(self):
                self.is_open = False

            def send_messages(self, messages):
                if not self.is_open:
                    self.open()
                for m in messages:
                    if server.drop_after is not None and len(server.sent) == server.drop_after:
                        server.drop_after = None
                        self.is_open = False
                        raise smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
                    if m.to[0] in server.refuse:
                        raise smtplib.SMTPRecipientsRefused({m.to[0]: (550, b"No such user")})
                    server.sent.append((m.subject, m.body, m.from_email, tuple(m.to)))
                    self.count += 1
                return len(messages)

        return Connection()


class EmailWorld(TestCase):
    def setUp(self):
        self.people = [make_user(f"person{i:03d}", "Requester") for i in range(25)]

    def pending(self, n, attempts=0, status=EmailStatus.PENDING):
        return [Notification.objects.create(recipient=self.people[i % len(self.people)], title=f"Example {i}",
                                            message="Invented message.", link="/tickets/", email_status=status,
                                            email_attempts=attempts) for i in range(n)]

    def statuses(self):
        return sorted(set(Notification.objects.values_list("email_status", "email_attempts")))


class BatchDeliveryTests(EmailWorld):
    def test_one_connection_per_batch_and_the_same_emails_as_before(self):
        notes_ = self.pending(250)
        # reference: the previous way (one connection per e-mail, Django's in-memory backend)
        sid = transaction.savepoint()
        notes.send_pending()
        before = sorted((m.subject, m.body, m.from_email, tuple(m.to)) for m in mail.outbox)
        transaction.savepoint_rollback(sid)
        mail.outbox.clear()
        server = FakeMailServer()
        with override_settings(NOTIFICATION_EMAIL_BATCH_SIZE=100), mock.patch.object(notes, "get_connection", server):
            self.assertEqual(notes.send_pending(), (250, 250))
        self.assertEqual(server.opened, 3)  # 100 + 100 + 50
        self.assertEqual(sorted(server.sent), before)
        self.assertEqual(len(before), len(notes_))
        self.assertEqual(self.statuses(), [(EmailStatus.SENT, 1)])
        self.assertFalse(any(c.is_open for c in server.connections))  # every connection closed

    def test_batch_size_one_is_the_previous_behaviour(self):
        self.pending(7)
        server = FakeMailServer()
        with override_settings(NOTIFICATION_EMAIL_BATCH_SIZE=1), mock.patch.object(notes, "get_connection", server):
            notes.send_pending()
        self.assertEqual((server.opened, len(server.sent)), (7, 7))

    def test_refused_email_fails_alone_and_the_rest_is_sent(self):
        self.pending(10)
        server = FakeMailServer(refuse={"person003@example.test"})
        with mock.patch.object(notes, "get_connection", server):
            self.assertEqual(notes.send_pending(), (10, 9))
        bad = Notification.objects.get(recipient__username="person003")
        self.assertEqual((bad.email_status, bad.email_attempts), (EmailStatus.FAILED, 1))
        self.assertIn("SMTPRecipientsRefused", bad.email_error)
        self.assertEqual(Notification.objects.filter(email_status=EmailStatus.SENT).count(), 9)
        self.assertEqual(server.opened, 2)  # reconnected once after the refusal

    def test_dropped_connection_is_reopened_for_the_next_email(self):
        self.pending(10)
        server = FakeMailServer(drop_after=4)
        with mock.patch.object(notes, "get_connection", server):
            self.assertEqual(notes.send_pending(), (10, 9))
        self.assertEqual(Notification.objects.filter(email_status=EmailStatus.FAILED).count(), 1)
        self.assertEqual(server.opened, 2)
        with mock.patch.object(notes, "get_connection", FakeMailServer()):  # the job retries the failed one
            self.assertEqual(notes.send_pending(), (1, 1))
        self.assertEqual(Notification.objects.filter(email_status=EmailStatus.SENT).count(), 10)

    def test_unreachable_server_stops_early_and_nothing_is_lost(self):
        self.pending(20)
        with mock.patch.object(notes, "get_connection", FakeMailServer(unreachable=True)):
            self.assertEqual(notes.send_pending(), (3, 0))  # stops after 3 connection failures in a row
        self.assertEqual(Notification.objects.filter(email_status=EmailStatus.FAILED, email_attempts=1).count(), 3)
        self.assertEqual(Notification.objects.filter(email_status=EmailStatus.PENDING, email_attempts=0).count(), 17)
        server = FakeMailServer()
        with mock.patch.object(notes, "get_connection", server):
            self.assertEqual(notes.send_pending(), (20, 20))  # the server is back: everything goes, once
        self.assertEqual(len(server.sent), 20)
        self.assertEqual(Notification.objects.filter(email_status=EmailStatus.SENT).count(), 20)

    def test_retry_limit_is_unchanged(self):
        self.pending(2, attempts=4, status=EmailStatus.FAILED)
        self.pending(1, attempts=5, status=EmailStatus.FAILED)  # NOTIFICATION_EMAIL_MAX_ATTEMPTS reached
        server = FakeMailServer()
        with mock.patch.object(notes, "get_connection", server):
            self.assertEqual(notes.send_pending(), (2, 2))
        self.assertEqual(len(server.sent), 2)

    def test_email_claimed_by_another_sender_during_the_batch_is_skipped(self):
        first, second, third = self.pending(3)
        server = FakeMailServer()
        original = server.__call__

        def connection_factory(**kwargs):
            conn = original(**kwargs)
            send = conn.send_messages

            def send_and_interfere(messages):
                if len(server.sent) == 0:  # another sender takes the second e-mail meanwhile
                    Notification.objects.filter(pk=second.pk).update(email_status=EmailStatus.SENDING)
                return send(messages)

            conn.send_messages = send_and_interfere
            return conn

        with mock.patch.object(notes, "get_connection", side_effect=connection_factory):
            self.assertEqual(notes.send_pending(), (2, 2))
        self.assertEqual(sorted(s[3][0] for s in server.sent), sorted([first.recipient.email, third.recipient.email]))
        self.assertEqual(Notification.objects.get(pk=second.pk).email_attempts, 0)  # never tried by this run

    def test_immediate_mode_sends_one_event_over_one_connection(self):
        rows = self.pending(12)
        server = FakeMailServer()
        with mock.patch.object(notes, "get_connection", server):
            self.assertEqual(notes.send_emails([n.pk for n in rows]), 12)
        self.assertEqual((server.opened, len(server.sent)), (1, 12))

    def test_connection_problem_classification(self):
        self.assertTrue(notes.is_connection_problem(ConnectionRefusedError()))
        self.assertTrue(notes.is_connection_problem(smtplib.SMTPServerDisconnected()))
        self.assertTrue(notes.is_connection_problem(TimeoutError()))
        self.assertFalse(notes.is_connection_problem(smtplib.SMTPRecipientsRefused({})))
        self.assertFalse(notes.is_connection_problem(smtplib.SMTPDataError(554, b"rejected")))
        self.assertFalse(notes.is_connection_problem(ValueError("bad template")))
        self.assertFalse(notes.is_connection_problem(None))
