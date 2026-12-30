"""Phase 10 - hardening: sign-in lockout, vendor-status gate, idle timeout, error pages, operations
(job runs, backup/restore, system status, serve command), email queue mode, upload switches, small fixes."""
import io
import json
import os
import shutil
import sys
import tempfile
import zipfile
from datetime import timedelta
from pathlib import Path
from unittest import mock, skipIf, skipUnless

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model
from django.contrib.auth.models import Group
from django.core import mail
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.template.loader import render_to_string
from django.db import connection
from django.test import Client, RequestFactory, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.audit_logs.models import LoginEvent, LoginHistory
from apps.audit_logs.services import lockout_state
from apps.common.uploads import validate_upload
from apps.knowledge_base import services as kb
from apps.knowledge_base.formatting import render_body
from apps.knowledge_base.models import KBCategory
from apps.notifications import services as notify_services
from apps.notifications.models import EmailStatus, Notification
from apps.operations import services as ops
from apps.operations.models import JobRun
from apps.vendors.models import Vendor

User = get_user_model()
PW = "Str0ng-Test-Pass!"


def make_user(username, role=None, **kw):
    user = User.objects.create_user(username, email=f"{username}@example.test", password=PW, **kw)
    if role:
        user.groups.add(Group.objects.get(name=role))
    return user


def fail_login(client, username, times=1):
    for _ in range(times):
        client.post(reverse("accounts:login"), {"username": username, "password": "wrong-password-1"})


# ===================================================================== sign-in lockout
@override_settings(LOGIN_FAILURE_LIMIT=3, LOGIN_IP_FAILURE_LIMIT=6, LOGIN_LOCKOUT_MINUTES=15)
class LockoutTests(TestCase):
    def setUp(self):
        self.user = make_user("alice", "Requester")

    def test_account_locks_after_limit_and_correct_password_is_refused(self):
        fail_login(self.client, "alice", 3)
        r = self.client.post(reverse("accounts:login"), {"username": "alice", "password": PW})
        self.assertEqual(r.status_code, 200)  # not signed in
        self.assertContains(r, "Too many failed sign-in attempts")
        self.assertContains(r, "15 minutes")
        self.assertFalse("_auth_user_id" in self.client.session)
        self.assertEqual(LoginHistory.objects.filter(event=LoginEvent.BLOCKED).count(), 1)
        self.assertEqual(LoginHistory.objects.filter(event=LoginEvent.FAILED).count(), 3)  # blocked attempt not counted again

    def test_lock_expires_after_the_window(self):
        fail_login(self.client, "alice", 3)
        later = timezone.now() + timedelta(minutes=16)  # login history is append-only, so move the clock instead
        with mock.patch("apps.audit_logs.services.timezone") as tz:
            tz.now.return_value = later
            self.assertFalse(lockout_state("alice")[0])
            r = self.client.post(reverse("accounts:login"), {"username": "alice", "password": PW})
        self.assertRedirects(r, reverse("dashboard:home"))

    def test_successful_sign_in_resets_the_count(self):
        fail_login(self.client, "alice", 2)
        self.client.post(reverse("accounts:login"), {"username": "alice", "password": PW})
        self.client.post(reverse("accounts:logout"))
        fail_login(self.client, "alice", 2)  # 2 after the success: below the limit
        self.assertFalse(lockout_state("alice")[0])

    def test_username_is_case_insensitive(self):
        fail_login(self.client, "ALICE", 3)
        self.assertTrue(lockout_state("alice")[0])

    def test_many_usernames_from_one_address_lock_the_address(self):
        for name in ("u1", "u2", "u3", "u4", "u5", "u6"):
            fail_login(self.client, name, 1)
        r = self.client.post(reverse("accounts:login"), {"username": "alice", "password": PW})
        self.assertContains(r, "Too many failed sign-in attempts")
        other = Client(REMOTE_ADDR="10.0.0.9")  # another address is not affected
        self.assertEqual(other.post(reverse("accounts:login"), {"username": "alice", "password": PW}).status_code, 302)

    def test_backend_also_protects_other_sign_in_forms(self):
        fail_login(self.client, "alice", 3)
        request = RequestFactory().post("/admin/login/")
        self.assertIsNone(authenticate(request, username="alice", password=PW))
        self.assertTrue(LoginHistory.objects.filter(event=LoginEvent.BLOCKED).exists())

    @override_settings(LOGIN_FAILURE_LIMIT=0, LOGIN_IP_FAILURE_LIMIT=0)
    def test_limits_can_be_switched_off(self):
        fail_login(self.client, "alice", 5)
        self.assertEqual(self.client.post(reverse("accounts:login"), {"username": "alice", "password": PW}).status_code, 302)


# ===================================================================== vendor status gate
class VendorGateTests(TestCase):
    def setUp(self):
        self.acme = Vendor.objects.create(name="Acme Software", status="active")
        self.vu = make_user("vu", "Vendor User", vendor=self.acme)

    def test_staff_of_suspended_vendor_cannot_sign_in(self):
        self.acme.status = "suspended"
        self.acme.save()
        r = self.client.post(reverse("accounts:login"), {"username": "vu", "password": PW})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Invalid username or password")

    def test_open_session_ends_when_vendor_is_suspended(self):
        self.client.login(username="vu", password=PW)
        self.assertEqual(self.client.get(reverse("tickets:ticket_list")).status_code, 200)
        Vendor.objects.filter(pk=self.acme.pk).update(status="terminated")
        r = self.client.get(reverse("tickets:ticket_list"))
        self.assertEqual(r.status_code, 302)
        self.assertIn(reverse("accounts:login"), r["Location"])

    def test_internal_users_are_not_affected(self):
        make_user("staff", "Support Staff")
        self.assertTrue(self.client.login(username="staff", password=PW))


# ===================================================================== idle timeout
class IdleTimeoutTests(TestCase):
    def setUp(self):
        make_user("bob", "Requester")
        self.client.login(username="bob", password=PW)

    def _age_session(self, key, seconds):
        session = self.client.session
        session[key] = int(timezone.now().timestamp()) - seconds
        session.save()

    @override_settings(SESSION_IDLE_TIMEOUT_MINUTES=30)
    def test_signed_out_after_inactivity(self):
        self.assertEqual(self.client.get(reverse("dashboard:home")).status_code, 200)
        self._age_session("_tv_last_seen", 31 * 60)
        r = self.client.get(reverse("tickets:ticket_list"))
        self.assertRedirects(r, f"{reverse('accounts:login')}?next={reverse('tickets:ticket_list')}", fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)

    @override_settings(SESSION_IDLE_TIMEOUT_MINUTES=30)
    def test_activity_keeps_the_session(self):
        self.client.get(reverse("dashboard:home"))
        self._age_session("_tv_last_seen", 10 * 60)
        self.assertEqual(self.client.get(reverse("dashboard:home")).status_code, 200)

    @override_settings(SESSION_IDLE_TIMEOUT_MINUTES=30)
    def test_absolute_limit_still_applies(self):
        self.client.get(reverse("dashboard:home"))
        self._age_session("_tv_started", settings.SESSION_COOKIE_AGE + 60)
        self.assertEqual(self.client.get(reverse("dashboard:home")).status_code, 302)

    def test_off_by_default(self):
        self._age_session("_tv_last_seen", 24 * 3600)
        self.assertEqual(self.client.get(reverse("dashboard:home")).status_code, 200)


# ===================================================================== error pages, settings
class ErrorPageTests(TestCase):
    def test_500_page_renders_without_request_context(self):
        html = render_to_string("500.html")
        self.assertIn("Something went wrong", html)
        self.assertIn(settings.APP_NAME, html)
        self.assertIn("css/app.css?v=", html)

    def test_server_error_uses_the_branded_page(self):
        make_user("carol", "Requester")
        client = Client(raise_request_exception=False)
        client.login(username="carol", password=PW)
        with mock.patch("apps.dashboard.views.services.dashboard", side_effect=RuntimeError("boom")):
            r = client.get(reverse("dashboard:home"))
        self.assertEqual(r.status_code, 500)
        self.assertContains(r, "Something went wrong", status_code=500)

    def test_csrf_failure_page(self):
        client = Client(enforce_csrf_checks=True)
        r = client.post(reverse("accounts:login"), {"username": "x", "password": "y"})
        self.assertEqual(r.status_code, 403)
        self.assertContains(r, "This form has expired", status_code=403)

    def test_400_page(self):
        self.assertIn("could not be understood", render_to_string("400.html"))

    def test_logging_reports_server_errors(self):
        self.assertIn("mail_admins", settings.LOGGING["loggers"]["django.request"]["handlers"])
        self.assertEqual(settings.LOGGING["loggers"]["django.request"]["level"], "ERROR")

    def test_https_settings_default_off_for_local_use(self):
        self.assertFalse(settings.SECURE_SSL_REDIRECT)
        self.assertEqual(settings.SECURE_HSTS_SECONDS, 0)
        self.assertIn("whitenoise.middleware.WhiteNoiseMiddleware", settings.MIDDLEWARE)


# ===================================================================== email queue mode
class EmailModeTests(TestCase):
    def setUp(self):
        self.u = make_user("dave", "Requester")

    @override_settings(NOTIFICATION_EMAIL_MODE="queue")
    def test_queue_mode_leaves_email_for_the_scheduled_job(self):
        with self.captureOnCommitCallbacks(execute=True):
            notify_services.notify(recipients=[self.u], event_type="other", title="Hello")
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(Notification.objects.get().email_status, EmailStatus.PENDING)
        call_command("send_pending_notifications", stdout=io.StringIO())
        self.assertEqual(len(mail.outbox), 1)
        run = JobRun.objects.get(name="send_pending_notifications")
        self.assertEqual((run.status, run.message), (JobRun.Status.OK, "1 tried, 1 sent"))

    def test_immediate_mode_is_the_default(self):
        with self.captureOnCommitCallbacks(execute=True):
            notify_services.notify(recipients=[self.u], event_type="other", title="Hello")
        self.assertEqual(len(mail.outbox), 1)


# ===================================================================== job runs and system status
class JobRunTests(TestCase):
    def test_success_and_failure_are_recorded(self):
        with ops.record_job("backup") as run:
            run.message = "fine"
        with self.assertRaises(RuntimeError):
            with ops.record_job("backup"):
                raise RuntimeError("disk full")
        ok, failed = JobRun.objects.order_by("started_at", "id")
        self.assertEqual((ok.status, ok.message), ("ok", "fine"))
        self.assertEqual(failed.status, "failed")
        self.assertIn("disk full", failed.message)
        self.assertIsNotNone(failed.finished_at)

    def test_old_runs_are_pruned(self):
        with mock.patch.object(ops, "KEEP_RUNS_PER_JOB", 3):
            for _ in range(5):
                with ops.record_job("check_sla"):
                    pass
        self.assertEqual(JobRun.objects.filter(name="check_sla").count(), 3)

    def test_staleness_counts_only_scheduled_runs(self):
        status = ops.job_status("check_sla")
        self.assertEqual(status.state, "never")
        with ops.record_job("check_sla", source=JobRun.Source.MANUAL):
            pass
        self.assertTrue(ops.job_status("check_sla").is_stale)  # a manual "Run now" does not prove the schedule
        call_command("check_sla", stdout=io.StringIO())
        status = ops.job_status("check_sla")
        self.assertEqual(status.state, "ok")
        JobRun.objects.update(started_at=timezone.now() - timedelta(minutes=20))
        self.assertEqual(ops.job_status("check_sla").state, "stale")

    def test_missing_sla_checks_are_shown_on_system_status_not_on_the_overview(self):
        """Owner decision of 29 Dec 2026: no banner on the SLA overview; administrators see the job on System status."""
        def job_row():
            html = self.client.get(reverse("operations:status")).content.decode()
            return html[html.index("<code>check_sla</code>"):].split("</li>")[0]
        make_user("adm", "System Administrator")
        self.client.login(username="adm", password=PW)
        self.assertNotContains(self.client.get(reverse("sla:overview")), "Automatic SLA checks are not running")
        self.assertIn("Never run by the scheduler", job_row())
        self.assertNotIn("On schedule", job_row())
        call_command("check_sla", stdout=io.StringIO())
        self.assertIn("On schedule", job_row())

    def test_manual_check_button_is_recorded(self):
        make_user("adm", "System Administrator")
        self.client.login(username="adm", password=PW)
        self.client.post(reverse("sla:run_check"))
        self.assertEqual(JobRun.objects.get().source, JobRun.Source.MANUAL)

    def test_purge_command_is_recorded(self):
        call_command("purge_notifications", stdout=io.StringIO())
        self.assertEqual(JobRun.objects.get().name, "purge_notifications")


class SystemStatusPageTests(TestCase):
    def setUp(self):
        self.adm = make_user("adm", "System Administrator")
        make_user("sup", "Support Staff")

    def test_administrator_sees_checks_jobs_and_backups(self):
        self.client.login(username="adm", password=PW)
        r = self.client.get(reverse("operations:status"))
        self.assertEqual(r.status_code, 200)
        for text in ("Debug mode", "Sign-in lockout", "Scheduled jobs", "check_sla", "No backups yet", "Mail delivery"):
            self.assertContains(r, text)
        self.assertNotContains(r, settings.SECRET_KEY)
        self.assertContains(self.client.get(reverse("dashboard:home")), reverse("operations:status"))  # sidebar
        # The development roadmap was removed from the dashboard (owner decision, Dec 2026) - also for administrators.
        self.assertNotContains(self.client.get(reverse("dashboard:home")), "Development roadmap")

    def test_other_roles_are_refused(self):
        self.client.login(username="sup", password=PW)
        self.assertEqual(self.client.get(reverse("operations:status")).status_code, 403)
        self.assertNotContains(self.client.get(reverse("dashboard:home")), reverse("operations:status"))

    def test_status_command(self):
        out = io.StringIO()
        call_command("system_status", stdout=out)
        self.assertIn("Debug mode", out.getvalue())
        self.assertIn("check_sla", out.getvalue())

    def test_checks_flag_debug_and_missing_backups(self):
        with override_settings(DEBUG=True):
            states = {c.title: c.state for c in ops.configuration_checks()}
        self.assertEqual(states["Debug mode"], "fail")
        self.assertEqual(states["Backups"], "fail")


# ===================================================================== backup and restore
@skipUnless(connection.vendor == "sqlite", "the backup command copies SQLite databases (PostgreSQL: pg_dump)")
class BackupRestoreTests(TransactionTestCase):
    """TransactionTestCase: SQLite backups must run outside an open transaction, like the real command."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.override = override_settings(BACKUP_DIR=self.tmp / "backups", MEDIA_ROOT=self.tmp / "media", BACKUP_KEEP=3)
        self.override.enable()
        (self.tmp / "media" / "vendor_documents").mkdir(parents=True)
        (self.tmp / "media" / "vendor_documents" / "a.pdf").write_bytes(b"%PDF-1.4 test")

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_backup_creates_verified_folder(self):
        Vendor.objects.create(name="Backup Vendor")
        call_command("backup", stdout=io.StringIO())
        folders = ops.list_backups()
        self.assertEqual(len(folders), 1)
        manifest = ops.verify_backup(folders[0]["path"])
        self.assertEqual(manifest["row_counts"]["vendors.Vendor"], 1)
        self.assertEqual(manifest["media_files"], 1)
        self.assertIn("operations", manifest["migrations"])
        self.assertEqual(JobRun.objects.get(name="backup").status, "ok")

    def test_restore_brings_back_data_and_files_and_keeps_a_safety_copy(self):
        Vendor.objects.create(name="Before")
        folder = ops.create_backup()
        Vendor.objects.create(name="After")
        (self.tmp / "media" / "vendor_documents" / "a.pdf").unlink()
        call_command("restore", folder.name, "--yes", stdout=io.StringIO())
        self.assertEqual(list(Vendor.objects.values_list("name", flat=True)), ["Before"])
        self.assertTrue((self.tmp / "media" / "vendor_documents" / "a.pdf").exists())
        kinds = [b["kind"] for b in ops.list_backups()]
        self.assertIn("pre-restore", kinds)

    def test_damaged_backup_is_refused(self):
        folder = ops.create_backup()
        with open(folder / "db.sqlite3", "ab") as fh:
            fh.write(b"tampered")
        with self.assertRaises(CommandError):
            call_command("restore", str(folder), "--yes", stdout=io.StringIO())

    def test_media_zip_cannot_escape_the_media_folder(self):
        folder = ops.create_backup()
        with zipfile.ZipFile(folder / "media.zip", "w") as zf:
            zf.writestr("../escaped.txt", "x")
        manifest = json.loads((folder / "manifest.json").read_text())
        manifest["files"]["media.zip"]["sha256"] = ops._sha256(folder / "media.zip")
        (folder / "manifest.json").write_text(json.dumps(manifest))
        with self.assertRaises(ops.OperationError):
            ops.restore_backup(folder)
        self.assertFalse((self.tmp / "escaped.txt").exists())

    def test_retention_keeps_the_newest(self):
        names = []
        for i in range(5):
            with mock.patch.object(ops.timezone, "localtime", return_value=timezone.localtime() + timedelta(seconds=i)):
                names.append(ops.create_backup(include_media=False).name)
        remaining = [b["name"] for b in ops.list_backups()]
        self.assertEqual(remaining, list(reversed(names[-3:])))

    def test_listing_without_folder(self):
        out = io.StringIO()
        call_command("restore", stdout=out)
        self.assertIn("No backups found", out.getvalue())


@skipIf(connection.vendor == "sqlite", "only relevant on other databases")
class BackupOtherDatabaseTests(TestCase):
    # Phase 4 (Dec 2026): the backup command now makes PostgreSQL backups with pg_dump (tests/test_audit_phase4_deployment.py);
    # it still explains pg_dump when the PostgreSQL client tools cannot be found.
    def test_backup_explains_pg_dump(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(PG_BIN_DIR=tmp, BACKUP_DIR=tmp):
            with self.assertRaisesMessage(ops.OperationError, "pg_dump"):
                ops.create_backup()


# ===================================================================== serve command
class ServeCommandTests(TestCase):
    @override_settings(DEBUG=True)
    def test_refuses_debug_for_other_computers(self):
        with self.assertRaisesMessage(CommandError, "while DEBUG=True"):
            call_command("serve", host="0.0.0.0")

    @override_settings(DEBUG=True)
    def test_refuses_debug_without_flag(self):
        with self.assertRaisesMessage(CommandError, "DEBUG=True is for development"):
            call_command("serve")

    @override_settings(DEBUG=False, STATIC_ROOT="/nonexistent/static-root")
    def test_requires_collected_static_files(self):
        with self.assertRaisesMessage(CommandError, "collectstatic"):
            call_command("serve")

    def test_starts_waitress_with_options(self):
        tmp = tempfile.mkdtemp()
        try:
            with override_settings(DEBUG=False, STATIC_ROOT=tmp), mock.patch("waitress.serve") as serve, \
                    mock.patch.dict("os.environ", {"WAITRESS_TRUSTED_PROXY": "127.0.0.1"}):
                call_command("serve", host="0.0.0.0", port=8123, threads=4, stdout=io.StringIO(), stderr=io.StringIO())
            kwargs = serve.call_args.kwargs
            self.assertEqual((kwargs["host"], kwargs["port"], kwargs["threads"]), ("0.0.0.0", 8123, 4))
            self.assertEqual(kwargs["trusted_proxy"], "127.0.0.1")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ===================================================================== uploads
class UploadHardeningTests(TestCase):
    OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64

    @override_settings(UPLOAD_ALLOW_LEGACY_OFFICE=False)
    def test_legacy_office_can_be_refused(self):
        with self.assertRaisesMessage(ValidationError, "not allowed"):
            validate_upload(SimpleUploadedFile("old.doc", self.OLE))
        validate_upload(SimpleUploadedFile("ok.pdf", b"%PDF-1.4"))

    def test_legacy_office_allowed_by_default(self):
        validate_upload(SimpleUploadedFile("old.doc", self.OLE))

    def _cmd(self, code):
        return f'"{sys.executable}" -c "import sys, os; assert os.path.exists(sys.argv[1]); sys.exit({code})" "{{path}}"'

    def test_scan_accepts_clean_file(self):
        with override_settings(UPLOAD_SCAN_COMMAND=self._cmd(0)):
            validate_upload(SimpleUploadedFile("ok.pdf", b"%PDF-1.4"))

    def test_scan_rejects_infected_file(self):
        with override_settings(UPLOAD_SCAN_COMMAND=self._cmd(2)):
            with self.assertRaisesMessage(ValidationError, "rejected by the virus scan"):
                validate_upload(SimpleUploadedFile("bad.pdf", b"%PDF-1.4"))

    def test_scan_timeout_rejects(self):
        cmd = f'"{sys.executable}" -c "import time; time.sleep(5)"'
        with override_settings(UPLOAD_SCAN_COMMAND=cmd, UPLOAD_SCAN_TIMEOUT=1):
            with self.assertRaisesMessage(ValidationError, "in time"):
                validate_upload(SimpleUploadedFile("slow.pdf", b"%PDF-1.4"))


# ===================================================================== small fixes
class SmallFixTests(TestCase):
    def test_tag_filter_matches_whole_tags_only(self):
        tm = make_user("tm", "Ticket Manager")
        cat = KBCategory.objects.filter(parent__isnull=True).first()
        for title, tags in (("A", "erp,finance"), ("B", "erp-reports"), ("C", "enterprise,erp"), ("D", "x,erp,y")):
            a = kb.create_article(actor=tm, title=title, article_type="faq", category=cat, summary="s", body="b", tags=tags,
                                  audience="everyone")
            kb.change_status(article=a, actor=tm, new_status="published")
        self.client.login(username="tm", password=PW)
        r = self.client.get(reverse("kb:article_list"), {"tag": "erp"})
        self.assertEqual(sorted(a.title for a in r.context["articles"]), ["A", "C", "D"])

    def test_bold_markers_inside_links_do_not_break_them(self):
        html = render_body("https://x.com/**a**b and **bold**")
        self.assertIn('href="https://x.com/**a**b"', html)
        self.assertIn("<strong>bold</strong>", html)
        self.assertIn("<strong>see <a", render_body("**see [a](https://e.com/x)**"))

    def test_text_colour_tokens_meet_wcag_aa(self):
        css = (Path(settings.BASE_DIR) / "static" / "css" / "app.css").read_text()
        self.assertIn("--tv-text-3: #6b7280;", css)
        self.assertIn("--tv-text-3: #8b95a7;", css)
        self.assertNotIn("--tv-text-3: #94a3b8;", css)

    def test_new_sign_in_event_label(self):
        self.assertEqual(LoginEvent.BLOCKED.label, "Sign-in blocked")


# ===================================================================== SLA figures cache
class SLAFiguresCacheTests(TestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.adm = make_user("adm", "System Administrator")
        self.tm = make_user("tm", "Ticket Manager")

    @override_settings(SLA_FIGURES_CACHE_SECONDS=60)
    def test_overview_is_computed_once_per_scope_and_refreshed_by_a_check(self):
        from apps.sla import services as sla

        with mock.patch.object(sla, "overview", wraps=sla.overview) as spy:
            self.client.login(username="adm", password=PW)
            self.client.get(reverse("sla:overview"))
            self.client.get(reverse("sla:overview"))
            self.assertEqual(spy.call_count, 1)
            self.client.login(username="tm", password=PW)  # also sees all tickets: shares the cached copy
            self.client.get(reverse("sla:overview"))
            self.assertEqual(spy.call_count, 1)
            sla.run_check()
            self.client.get(reverse("sla:overview"))
            self.assertEqual(spy.call_count, 2)

    @override_settings(SLA_FIGURES_CACHE_SECONDS=60)
    def test_users_with_limited_visibility_get_their_own_copy(self):
        from apps.sla import services as sla

        sup = make_user("vu-like", "Requester")
        self.assertEqual(sla._figures_scope(self.adm), "all")
        self.assertEqual(sla._figures_scope(sup), f"user-{sup.pk}")

    def test_cache_off_recomputes(self):
        from apps.sla import services as sla

        calls = []
        sla.cached_figures("x", self.adm, lambda: calls.append(1))
        sla.cached_figures("x", self.adm, lambda: calls.append(1))
        self.assertEqual(len(calls), 2)


class ProductionTemplateTests(TestCase):
    """The production .env template must work after init_env without hand-editing the admin path."""

    def _run_init_env(self, tmp):
        import shutil
        import subprocess
        from django.conf import settings as dj

        root = Path(tmp)
        (root / "scripts").mkdir()
        shutil.copy(Path(dj.BASE_DIR) / "scripts" / "init_env.py", root / "scripts" / "init_env.py")
        shutil.copy(Path(dj.BASE_DIR) / ".env.production.example", root / ".env.production.example")
        subprocess.run([sys.executable, str(root / "scripts" / "init_env.py"), "--production"],
                       check=True, capture_output=True)
        return (root / ".env").read_text(encoding="utf-8")

    def test_init_env_generates_admin_path_and_secret(self):
        import re
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            env = self._run_init_env(tmp)
        admin = re.search(r"^DJANGO_ADMIN_URL=(.*)$", env, re.M).group(1)
        self.assertRegex(admin, r"^manage-[0-9a-f]{12}/$")
        key = re.search(r"^DJANGO_SECRET_KEY=(.*)$", env, re.M).group(1)
        self.assertGreaterEqual(len(key), 50)
        self.assertNotIn("<", key)

    def test_placeholder_admin_url_gives_clear_error(self):
        import subprocess

        from django.conf import settings as dj

        env = {**os.environ, "DJANGO_ADMIN_URL": "manage-<random-word>/", "DJANGO_SECRET_KEY": "x" * 50}
        proc = subprocess.run([sys.executable, "-c", "import django, os; os.environ['DJANGO_SETTINGS_MODULE']='config.settings'; django.setup()"],
                              cwd=dj.BASE_DIR, env=env, capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("DJANGO_ADMIN_URL must be a plain path", proc.stderr)


class JobRunnerTests(TestCase):
    """`manage.py run_jobs`: built-in runner started by run.bat, so the SLA warning clears without Task Scheduler."""

    def test_once_runs_due_jobs_and_clears_sla_warning(self):
        from apps.operations.models import JobRun
        from apps.operations.services import job_status

        self.assertTrue(job_status("check_sla").is_stale)
        out = io.StringIO()
        call_command("run_jobs", "--once", stdout=out)
        names = set(JobRun.objects.filter(source=JobRun.Source.SCHEDULED).values_list("name", flat=True))
        self.assertEqual(names, {"check_sla", "send_pending_notifications", "purge_notifications"})  # no backup
        self.assertFalse(job_status("check_sla").is_stale)
        self.assertIn("check_sla: ok", out.getvalue())

    def test_recent_runs_are_not_repeated(self):
        from apps.operations.management.commands.run_jobs import due_jobs
        from apps.operations.models import JobRun

        call_command("run_jobs", "--once", stdout=io.StringIO())
        before = JobRun.objects.count()
        call_command("run_jobs", "--once", stdout=io.StringIO())
        self.assertEqual(JobRun.objects.count(), before)
        later = timezone.now() + timedelta(minutes=6)
        self.assertEqual(due_jobs(["check_sla", "send_pending_notifications", "purge_notifications"], now=later),
                         ["check_sla"])

    def test_failure_is_recorded_and_runner_continues(self):
        from apps.operations.models import JobRun

        with mock.patch("apps.sla.services.run_check", side_effect=RuntimeError("boom")):
            out = io.StringIO()
            call_command("run_jobs", "--once", stdout=out)
        self.assertIn("check_sla: FAILED", out.getvalue())
        self.assertEqual(JobRun.objects.get(name="check_sla").status, JobRun.Status.FAILED)
        self.assertTrue(JobRun.objects.filter(name="send_pending_notifications", status="ok").exists())

    def test_sla_overview_has_no_job_runner_banner(self):  # hidden since 29 Dec 2026, owner decision
        User = get_user_model()
        admin = User.objects.create_superuser("slaadmin", "slaadmin@example.test", "Str0ng-Test-Pass!")
        self.client.force_login(admin)
        r = self.client.get(reverse("sla:overview"))
        self.assertNotContains(r, "Automatic SLA checks are not running")
        self.assertNotContains(r, "run_jobs")
        self.assertContains(self.client.get(reverse("operations:status")), "run_jobs")  # the instructions are there
