"""Notification emails in "immediate" mode are sent by a background thread (technical audit ARCH-002, Dec 2026).

The request that saves a change no longer waits for the mail server. Invented data only.
"""
import threading
import time
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import SimpleTestCase, TestCase, override_settings

from apps.notifications import sender as sender_module
from apps.notifications import services
from apps.notifications.models import EmailStatus
from apps.notifications.sender import BackgroundSender

User = get_user_model()


class BackgroundSenderTests(SimpleTestCase):
    def test_submit_returns_at_once_and_sends_in_another_thread(self):
        release, seen = threading.Event(), []

        def slow_send(pks):
            release.wait(5)  # a slow mail server
            seen.append((pks, threading.current_thread().name))
        s = BackgroundSender(slow_send)
        started = time.perf_counter()
        s.submit([1, 2])
        self.assertLess(time.perf_counter() - started, 0.5)
        self.assertEqual(seen, [])
        self.assertFalse(s.wait(0.2))  # still sending
        release.set()
        self.assertTrue(s.wait(5))
        self.assertEqual(seen, [([1, 2], "notification-email-sender")])

    def test_batches_in_order_and_a_failure_does_not_stop_later_ones(self):
        seen = []

        def send(pks):
            if pks == [2]:
                raise ConnectionRefusedError("mail server down")
            seen.append(pks)
        s = BackgroundSender(send)
        with self.assertLogs("apps.notifications.sender", "ERROR"):
            for pks in ([1], [2], [3]):
                s.submit(pks)
            self.assertTrue(s.wait(5))
        self.assertEqual(seen, [[1], [3]])

    def test_one_thread_is_reused(self):
        names = []
        s = BackgroundSender(lambda pks: names.append(threading.get_ident()))
        for i in range(5):
            s.submit([i])
        self.assertTrue(s.wait(5))
        self.assertEqual(len(set(names)), 1)


class DeliverNowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.alice = User.objects.create_user("alice", email="alice@example.test", password="Str0ng-Test-Pass!")
        cls.bob = User.objects.create_user("bob", email="bob@example.test", password="Str0ng-Test-Pass!")

    def notify(self):
        with self.captureOnCommitCallbacks(execute=True):
            return services.notify(recipients=[self.alice, self.bob], event_type="ticket_created", title="Example",
                                   link="/tickets/")

    @override_settings(NOTIFICATION_EMAIL_MODE="immediate", NOTIFICATION_EMAIL_BACKGROUND=True)
    def test_background_mode_hands_the_emails_over_after_commit(self):
        fake = mock.Mock()
        with mock.patch.object(sender_module, "sender", fake):
            created = self.notify()
        fake.submit.assert_called_once_with([n.pk for n in created])
        self.assertEqual(mail.outbox, [])  # nothing sent inside the request
        for n in created:
            n.refresh_from_db()
            self.assertEqual(n.email_status, EmailStatus.PENDING)  # the job would still find it

    @override_settings(NOTIFICATION_EMAIL_MODE="immediate", NOTIFICATION_EMAIL_BACKGROUND=False)
    def test_without_background_emails_are_sent_in_the_request(self):
        fake = mock.Mock()
        with mock.patch.object(sender_module, "sender", fake):
            created = self.notify()
        fake.submit.assert_not_called()
        self.assertEqual(len(mail.outbox), 2)
        self.assertTrue(all(n.email_status == EmailStatus.SENT for n in
                            type(created[0]).objects.filter(pk__in=[c.pk for c in created])))

    @override_settings(NOTIFICATION_EMAIL_MODE="queue", NOTIFICATION_EMAIL_BACKGROUND=True)
    def test_queue_mode_unchanged(self):
        fake = mock.Mock()
        with mock.patch.object(sender_module, "sender", fake):
            self.notify()
        fake.submit.assert_not_called()
        self.assertEqual(mail.outbox, [])

    def test_system_status_describes_background_sending(self):
        from apps.operations.services import configuration_checks
        with override_settings(NOTIFICATION_EMAIL_MODE="immediate", NOTIFICATION_EMAIL_BACKGROUND=True):
            text = " ".join(str(c) for c in configuration_checks())
        self.assertIn("in the background right after saving", text)
