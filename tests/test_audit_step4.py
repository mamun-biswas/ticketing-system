"""Re-audit step 4 (Dec 2026): SEC-006 passwords masked in error reports, DB-005 expired sessions removed daily,
ARCH-005 each notification email sent by one sender only. Invented data only."""
import sys
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.core.management import call_command
from django.test import RequestFactory, TestCase
from django.urls import reverse
from django.utils import timezone
from django.views.debug import ExceptionReporter

from apps.accounts import views as account_views
from apps.notifications import services as notes
from apps.notifications.models import EmailStatus, Notification
from apps.operations.models import JobRun
from tests.test_phase6 import make_user

SECRET = "Example-Secret-Pass-9137"


class PasswordsMaskedInErrorReportsTests(TestCase):
    """If one of these views fails, Django's error report (e-mailed to ADMINS) must not contain the typed password."""

    def setUp(self):
        self.admin = make_user("ada", "System Administrator")
        self.target = make_user("rafi", "Requester")

    def report(self, view, path, data, **kwargs):
        request = RequestFactory().post(path, data)
        request.user = self.admin
        try:
            view(request, **kwargs)
        except RuntimeError:
            text = ExceptionReporter(request, *sys.exc_info()).get_traceback_text()
        else:
            self.fail("the view did not fail")
        self.assertIn("Example error", text)  # it is the report of this failure
        return text

    def test_new_user_form(self):
        with mock.patch.object(account_views.UserCreateView, "get_form_kwargs", side_effect=RuntimeError("Example error")):
            text = self.report(account_views.UserCreateView.as_view(), reverse("accounts:user_create"),
                               {"username": "new.person", "password1": SECRET, "password2": SECRET})
        self.assertNotIn(SECRET, text)
        self.assertIn("new.person", text)  # other fields are still shown

    def test_admin_password_reset(self):
        with mock.patch.object(account_views, "StyledSetPasswordForm", side_effect=RuntimeError("Example error")):
            text = self.report(account_views.user_password_reset,
                               reverse("accounts:user_password_reset", args=[self.target.pk]),
                               {"new_password1": SECRET, "new_password2": SECRET}, pk=self.target.pk)
        self.assertNotIn(SECRET, text)


class ExpiredSessionsTests(TestCase):
    def make_session(self, seconds):
        store = SessionStore()
        store["example"] = "value"
        store.set_expiry(seconds)
        store.create()
        Session.objects.filter(session_key=store.session_key).update(expire_date=timezone.now() + timedelta(seconds=seconds))
        return store.session_key

    def test_daily_clean_up_removes_only_expired_sessions(self):
        expired = [self.make_session(-3600), self.make_session(-60)]
        live = self.make_session(3600)
        out = StringIO()
        call_command("purge_notifications", stdout=out)
        self.assertEqual(list(Session.objects.values_list("session_key", flat=True)), [live])
        self.assertFalse(Session.objects.filter(session_key__in=expired).exists())
        self.assertIn("Removed 2 expired sign-in session(s).", out.getvalue())
        self.assertIn("2 expired sessions removed", JobRun.objects.get(name="purge_notifications").message)

    def test_signed_in_person_stays_signed_in(self):
        self.client.force_login(make_user("lina", "Requester"))
        call_command("purge_notifications", stdout=StringIO())
        self.assertEqual(self.client.get("/").status_code, 200)


class OneSenderPerEmailTests(TestCase):
    def setUp(self):
        self.person = make_user("rafi", "Requester")
        self.note = Notification.objects.create(recipient=self.person, title="Example", email_status=EmailStatus.PENDING)

    def test_job_running_while_the_background_sender_sends_does_not_send_again(self):
        calls = []

        def slow_mail_server(*args, **kwargs):
            calls.append(args[3])
            if len(calls) == 1:  # the scheduled job runs while the first sender is still talking to the mail server
                self.assertEqual(notes.send_pending(), (0, 0))
                self.assertEqual(notes.send_emails([self.note.pk]), 0)
            return 1

        with mock.patch.object(notes, "send_mail", side_effect=slow_mail_server):
            self.assertEqual(notes.send_emails([self.note.pk]), 1)
        self.assertEqual(len(calls), 1)
        self.note.refresh_from_db()
        self.assertEqual((self.note.email_status, self.note.email_attempts), (EmailStatus.SENT, 1))

    def test_claim_left_by_a_stopped_sender_is_sent_later_once(self):
        Notification.objects.filter(pk=self.note.pk).update(email_status=EmailStatus.SENDING, updated_at=timezone.now())
        with mock.patch.object(notes, "send_mail", return_value=1) as mail:
            self.assertEqual(notes.send_pending(), (0, 0))  # a fresh claim belongs to a sender still working
            Notification.objects.filter(pk=self.note.pk).update(
                updated_at=timezone.now() - notes.SENDING_STALE_AFTER - timedelta(minutes=1))
            self.assertEqual(notes.send_emails([self.note.pk]), 0)  # immediate mode never takes over a claim
            self.assertEqual(notes.send_pending(), (1, 1))
            self.assertEqual(notes.send_pending(), (0, 0))
        self.assertEqual(mail.call_count, 1)
        self.note.refresh_from_db()
        self.assertEqual(self.note.email_status, EmailStatus.SENT)

    def test_failure_is_recorded_and_retried_by_the_job(self):
        with mock.patch.object(notes, "send_mail", side_effect=OSError("Example mail server down")):
            self.assertEqual(notes.send_emails([self.note.pk]), 0)
        self.note.refresh_from_db()
        self.assertEqual((self.note.email_status, self.note.email_attempts), (EmailStatus.FAILED, 1))
        with mock.patch.object(notes, "send_mail", return_value=1):
            self.assertEqual(notes.send_pending(), (1, 1))
        self.note.refresh_from_db()
        self.assertEqual((self.note.email_status, self.note.email_attempts), (EmailStatus.SENT, 2))

    def test_sent_and_skipped_are_never_claimed(self):
        sent = Notification.objects.create(recipient=self.person, title="Done", email_status=EmailStatus.SENT)
        skipped = Notification.objects.create(recipient=self.person, title="No mail", email_status=EmailStatus.SKIPPED)
        with mock.patch.object(notes, "send_mail", return_value=1) as mail:
            self.assertEqual(notes.send_emails([sent.pk, skipped.pk]), 0)
            notes.send_pending()
        self.assertEqual(mail.call_count, 1)  # only the pending one from setUp
        self.assertEqual(Notification.objects.get(pk=sent.pk).email_status, EmailStatus.SENT)
        self.assertEqual(Notification.objects.get(pk=skipped.pk).email_status, EmailStatus.SKIPPED)
