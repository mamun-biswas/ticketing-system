"""Production-readiness audit, remediation phase 4 (deployment and scale, Dec 2026).

- log files shared by several processes never lose lines (ProcessSafeRotatingFileHandler) and long-running processes
  get their own files (LOG_FILE_TAG; the job runner uses "jobs");
- readiness probe /health/ready/ (database + uploads folder, no details in the answer);
- optional slow-request log (SLOW_REQUEST_MS; path without query string);
- PostgreSQL settings: DB_CONN_MAX_AGE (default 0 = unchanged), health checks, connect timeout;
- PostgreSQL backups with pg_dump (password only through the environment) and System status checks.
All data is invented.
"""
import io
import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest import mock, skipIf, skipUnless

from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.db import DatabaseError, connection
from django.test import SimpleTestCase, TestCase, override_settings

from apps.accounts.models import User
from apps.common.log_handlers import ProcessSafeRotatingFileHandler
from apps.operations import services as ops

BASE_DIR = Path(settings.BASE_DIR)


def _settings_in_subprocess(env, argv=("manage.py", "check")):
    """Load config.settings in a fresh interpreter (settings are read once per process) and return a few values."""
    code = (
        "import sys, json, os; sys.argv = %r; os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings';"
        "from config import settings as s;"
        "db = s.DATABASES['default'];"
        "print(json.dumps({'log': s.LOG_FILE_NAMES, 'tag': s.LOG_FILE_TAG, 'age': db.get('CONN_MAX_AGE'),"
        " 'health': db.get('CONN_HEALTH_CHECKS'), 'options': db.get('OPTIONS'), 'slow': s.SLOW_REQUEST_MS}))"
    ) % (list(argv),)
    full_env = {**os.environ, "LOG_TO_FILES": "False", "DJANGO_SECRET_KEY": "x" * 50, **env}
    out = subprocess.run([sys.executable, "-c", code], cwd=BASE_DIR, env=full_env, capture_output=True, text=True,
                         check=True)
    return json.loads(out.stdout.strip().splitlines()[-1])


# ===================================================================== log files
class LogHandlerTests(SimpleTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "app.log"
        self.logger = logging.getLogger(f"phase4-test-{id(self)}")
        self.logger.propagate = False
        self.logger.setLevel(logging.INFO)

    def tearDown(self):
        for handler in list(self.logger.handlers):
            handler.close()
            self.logger.removeHandler(handler)
        self.tmp.cleanup()

    def _handler(self):
        handler = ProcessSafeRotatingFileHandler(self.path, maxBytes=2000, backupCount=3, encoding="utf-8")
        self.logger.addHandler(handler)
        return handler

    def _lines(self):
        return sum(Path(p).read_text(encoding="utf-8").count("line ") for p in Path(self.tmp.name).glob("app.log*"))

    def test_rotates_normally(self):
        self._handler()
        for i in range(200):
            self.logger.info("line %03d %s", i, "x" * 40)
        self.assertTrue((Path(self.tmp.name) / "app.log.1").exists())

    def test_no_line_lost_when_the_file_cannot_be_renamed(self):
        """Windows refuses to rename a file another process has open; the standard handler then drops the line."""
        handler = self._handler()
        busy = PermissionError(32, "The process cannot access the file because it is being used by another process")
        with mock.patch("os.rename", side_effect=busy), mock.patch("os.replace", side_effect=busy):
            for i in range(200):
                self.logger.info("line %03d %s", i, "x" * 40)
        handler.flush()
        self.assertEqual(self._lines(), 200)
        self.assertFalse((Path(self.tmp.name) / "app.log.1").exists())

    def test_retries_rotation_later(self):
        handler = self._handler()
        busy = PermissionError(32, "busy")
        with mock.patch("os.rename", side_effect=busy), mock.patch("os.replace", side_effect=busy):
            for i in range(80):
                self.logger.info("line %03d %s", i, "x" * 40)
        with mock.patch("os.rename") as rename:  # within the waiting time: no new attempt
            self.logger.info("line extra %s", "x" * 40)
            rename.assert_not_called()
        handler._retry_after = time.monotonic() - 1  # waiting time over: rotation works again
        self.logger.info("line after %s", "x" * 40)
        self.assertTrue((Path(self.tmp.name) / "app.log.1").exists())

    def test_settings_use_the_safe_handler(self):
        handlers = settings.LOGGING["handlers"]
        for name in ("app_file", "error_file"):
            if name in handlers:
                self.assertEqual(handlers[name]["class"], "apps.common.log_handlers.ProcessSafeRotatingFileHandler")


class LogFileTagTests(SimpleTestCase):
    def test_default_names_unchanged(self):
        values = _settings_in_subprocess({"LOG_FILE_TAG": ""})
        self.assertEqual(values["log"], ["app.log", "error.log"])

    def test_job_runner_gets_its_own_files(self):
        values = _settings_in_subprocess({"LOG_FILE_TAG": ""}, argv=("manage.py", "run_jobs"))
        self.assertEqual(values["log"], ["app-jobs.log", "error-jobs.log"])

    def test_extra_server_process_gets_its_own_files(self):
        self.assertEqual(_settings_in_subprocess({"LOG_FILE_TAG": ""}, argv=("manage.py", "serve", "--port", "8001"))["log"],
                         ["app-8001.log", "error-8001.log"])
        self.assertEqual(_settings_in_subprocess({"LOG_FILE_TAG": ""}, argv=("manage.py", "serve", "--port=8002"))["log"],
                         ["app-8002.log", "error-8002.log"])
        self.assertEqual(_settings_in_subprocess({"LOG_FILE_TAG": ""}, argv=("manage.py", "serve"))["log"],
                         ["app.log", "error.log"])

    def test_tag_from_environment_is_sanitised(self):
        values = _settings_in_subprocess({"LOG_FILE_TAG": "../server 2"})
        self.assertEqual(values["tag"], "server2")
        self.assertEqual(values["log"], ["app-server2.log", "error-server2.log"])


# ===================================================================== readiness probe
class ReadinessTests(TestCase):
    def test_ready(self):
        response = self.client.get("/health/ready/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ok"})
        self.assertNotIn(settings.SESSION_COOKIE_NAME, response.cookies)

    def test_liveness_unchanged(self):
        self.assertEqual(self.client.get("/health/").json(), {"status": "ok"})

    def test_database_failure_gives_503_without_details(self):
        with mock.patch("django.db.models.query.QuerySet.first", side_effect=DatabaseError("connection refused")), \
                self.assertLogs("apps.dashboard.views", "WARNING") as logs:
            response = self.client.get("/health/ready/")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json(), {"status": "unavailable"})
        self.assertNotIn(b"refused", response.content)
        self.assertIn("database: DatabaseError", logs.output[0])

    def test_unusable_uploads_folder_gives_503(self):
        with tempfile.NamedTemporaryFile() as not_a_folder, override_settings(MEDIA_ROOT=not_a_folder.name), \
                self.assertLogs("apps.dashboard.views", "WARNING"):
            self.assertEqual(self.client.get("/health/ready/").status_code, 503)

    def test_uploads_folder_not_created_yet_is_fine(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(MEDIA_ROOT=os.path.join(tmp, "media")):
            self.assertEqual(self.client.get("/health/ready/").status_code, 200)


# ===================================================================== slow-request log
class SlowRequestLogTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user("slowlog", "slowlog@example.test", "Pass-Word-123")

    @override_settings(SLOW_REQUEST_MS=1)
    def test_slow_request_logged_without_query_string(self):
        self.client.force_login(self.user)
        real = time.perf_counter
        ticks = iter([100.0, 100.5])  # 500 ms
        with mock.patch("time.perf_counter", side_effect=lambda: next(ticks, real())), \
                self.assertLogs("apps.requests", "WARNING") as logs:
            self.client.get("/health/?q=secret-search-words")
        line = logs.output[0]
        self.assertIn("GET /health/ -> 200 in 500 ms", line)
        self.assertNotIn("secret", line)

    @override_settings(SLOW_REQUEST_MS=0)
    def test_off_by_default(self):
        with self.assertNoLogs("apps.requests", "WARNING"):
            self.client.get("/health/")

    def test_setting_default_off(self):
        self.assertEqual(_settings_in_subprocess({"SLOW_REQUEST_MS": ""})["slow"], 0)


# ===================================================================== database settings
class PostgresSettingsTests(SimpleTestCase):
    PG = {"DB_ENGINE": "postgresql", "DB_NAME": "x", "DB_USER": "x", "DB_HOST": "127.0.0.1"}

    def test_defaults_keep_previous_behaviour(self):
        values = _settings_in_subprocess({**self.PG, "DB_CONN_MAX_AGE": "", "DB_CONNECT_TIMEOUT": ""})
        self.assertEqual(values["age"], 0)
        self.assertTrue(values["health"])
        self.assertEqual(values["options"], {"connect_timeout": 10})

    def test_persistent_connections_from_environment(self):
        values = _settings_in_subprocess({**self.PG, "DB_CONN_MAX_AGE": "60", "DB_CONNECT_TIMEOUT": "5"})
        self.assertEqual(values["age"], 60)
        self.assertEqual(values["options"], {"connect_timeout": 5})


# ===================================================================== PostgreSQL backups
class PostgresToolTests(SimpleTestCase):
    def _fake_settings(self, **extra):
        db = {"NAME": "ticketing", "USER": "app_user", "PASSWORD": "not-a-real-password", "HOST": "db.example.test",
              "PORT": "5432"}
        return SimpleNamespace(DATABASES={"default": db}, PG_BIN_DIR="", PG_BACKUP_TIMEOUT=60, **extra)

    def test_password_only_in_environment(self):
        done = subprocess.CompletedProcess([], 0, stdout=b"", stderr=b"")
        with mock.patch.object(ops, "settings", self._fake_settings()), \
                mock.patch.object(ops, "postgres_tool", return_value="/usr/bin/pg_dump"), \
                mock.patch("subprocess.run", return_value=done) as run:
            ops._postgres_command("pg_dump", "--format=custom")
        cmd, kwargs = run.call_args[0][0], run.call_args[1]
        self.assertNotIn("not-a-real-password", " ".join(cmd))
        self.assertEqual(kwargs["env"]["PGPASSWORD"], "not-a-real-password")
        self.assertIn("--no-password", cmd)

    def test_failure_message_is_the_tool_error(self):
        failed = subprocess.CompletedProcess([], 1, stdout=b"", stderr=b"pg_dump: error: connection failed\n")
        with mock.patch.object(ops, "settings", self._fake_settings()), \
                mock.patch.object(ops, "postgres_tool", return_value="/usr/bin/pg_dump"), \
                mock.patch("subprocess.run", return_value=failed):
            with self.assertRaisesMessage(ops.OperationError, "pg_dump failed: pg_dump: error: connection failed"):
                ops._postgres_command("pg_dump")

    def test_missing_tool_explained(self):
        with tempfile.TemporaryDirectory() as tmp, override_settings(PG_BIN_DIR=tmp):
            self.assertIsNone(ops.postgres_tool("pg_dump"))
            with self.assertRaisesMessage(ops.OperationError, "PG_BIN_DIR"):
                ops._postgres_command("pg_dump")


@skipUnless(connection.vendor == "postgresql", "pg_dump backups need a PostgreSQL database")
class PostgresBackupTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.media = Path(self.tmp.name) / "media"
        (self.media / "ticket_attachments" / "1").mkdir(parents=True)
        (self.media / "ticket_attachments" / "1" / "a.txt").write_text("invented", encoding="utf-8")
        self.backups = Path(self.tmp.name) / "backups"

    def test_backup_verify_and_refused_sqlite_restore(self):
        if not ops.postgres_tool("pg_dump") or not ops.postgres_tool("pg_restore"):
            self.skipTest("PostgreSQL client tools not installed")
        with override_settings(MEDIA_ROOT=self.media, BACKUP_DIR=self.backups, BACKUP_KEEP=2):
            folder = ops.create_backup()
            manifest = ops.verify_backup(folder)
            self.assertEqual(manifest["database"], "postgresql")
            self.assertEqual(set(manifest["files"]), {"db.dump", "media.zip"})
            self.assertEqual(manifest["media_files"], 1)
            listing = subprocess.run([ops.postgres_tool("pg_restore"), "--list", str(folder / "db.dump")],
                                     capture_output=True, text=True, check=True).stdout
            self.assertIn("TABLE DATA public tickets_ticket", listing)
            with self.assertRaisesMessage(ops.OperationError, "pg_restore"):
                ops.restore_backup(folder)
            out = io.StringIO()  # the restore command checks it and changes nothing, without asking
            call_command("restore", folder.name, stdout=out)
            self.assertIn("checksums OK", out.getvalue())
            self.assertIn("Nothing was changed", out.getvalue())
            # retention works the same way as for SQLite backups
            ops.create_backup(include_media=False)
            ops.create_backup(include_media=False)
            self.assertEqual(len([b for b in ops.list_backups() if b["kind"] == "backup"]), 2)

    def test_damaged_dump_detected(self):
        if not ops.postgres_tool("pg_dump"):
            self.skipTest("PostgreSQL client tools not installed")
        with override_settings(MEDIA_ROOT=self.media, BACKUP_DIR=self.backups):
            folder = ops.create_backup(include_media=False)
            with open(folder / "db.dump", "r+b") as fh:
                fh.seek(100)
                fh.write(b"damaged")
            with self.assertRaisesMessage(ops.OperationError, "checksum"):
                ops.verify_backup(folder)


# ===================================================================== System status
class SystemStatusPhase4Tests(TestCase):
    def setUp(self):
        self.admin = User.objects.create_user("statusadmin", "statusadmin@example.test", "Pass-Word-123")
        self.admin.user_permissions.add(Permission.objects.get(codename="view_systemstatus"))

    def _checks(self):
        return {(c.area, c.title): c for c in ops.configuration_checks()}

    def test_disk_space_reported(self):
        check = self._checks()[("Data", "Free disk space")]
        self.assertIn("free", check.detail)
        self.assertIn(check.state, ("ok", "warn"))

    def test_disk_space_warns_when_nearly_full(self):
        usage = SimpleNamespace(total=100 * 2**30, used=96 * 2**30, free=4 * 2**30)
        with mock.patch("shutil.disk_usage", return_value=usage):
            self.assertEqual(self._checks()[("Data", "Free disk space")].state, "warn")

    @skipIf(connection.vendor != "postgresql", "PostgreSQL only")
    def test_postgres_connections_reported(self):
        check = self._checks()[("Data", "Database connections")]
        self.assertRegex(check.detail, r"^\d+ of \d+ in use")

    @skipIf(connection.vendor == "postgresql", "SQLite has no connection limit")
    def test_no_connection_line_on_sqlite(self):
        self.assertNotIn(("Data", "Database connections"), self._checks())

    def test_page_shows_new_lines(self):
        self.client.force_login(self.admin)
        response = self.client.get("/system/")
        self.assertContains(response, "Free disk space")


# ===================================================================== simultaneous SLA checks
from apps.notifications.models import Notification  # noqa: E402
from apps.sla import services as sla  # noqa: E402
from apps.sla.models import EscalationEvent, TicketSLA  # noqa: E402
from apps.tickets import services as tservices  # noqa: E402
from apps.tickets.models import Ticket, TicketHistory  # noqa: E402
from tests.test_phase6 import World, at, dt, new_ticket  # noqa: E402


class SimultaneousSLACheckTests(World):
    """Two SLA checks (job runner + Task Scheduler, or one per server process) handling the same ticket at the same
    moment: on PostgreSQL 16 with 10,034 running SLAs this produced 7,572 duplicate escalation notifications and 2,996
    duplicate breach records before the fix (results/p4_race_*). Here the other check's work is simulated."""

    def setUp(self):
        super().setUp()
        self.t = new_ticket(self.req, dt(3, 10), priority="high")
        with at(dt(3, 10, 5)):
            tservices.assign_ticket(ticket=self.t, actor=self.tm, assignee=self.sup, vendor=self.acme)
            tservices.add_comment(ticket=Ticket.objects.get(pk=self.t.pk), author=self.sup, body="looking")
        Notification.objects.all().delete()

    def _loaded(self):
        row = TicketSLA.objects.select_related("ticket", "policy__calendar").get(ticket=self.t)
        row.fired_rule_ids = set()  # what this check read before the other one fired
        return row

    def test_escalation_fired_by_the_other_check_is_not_repeated(self):
        row = self._loaded()
        status = sla.evaluate(row, dt(3, 16))  # 75 %: level 1 due
        rule = row.policy.rules.get(at_percent=75, metric="resolution")
        EscalationEvent.objects.create(sla=row, rule=rule, fired_at=dt(3, 16), percent_used=75, notified=3)  # other check
        history = TicketHistory.objects.filter(ticket=self.t, field="sla").count()
        self.assertEqual(sla.process_escalations(row, status, dt(3, 16)), 0)
        self.assertFalse(Notification.objects.exists())
        self.assertEqual(TicketHistory.objects.filter(ticket=self.t, field="sla").count(), history)
        self.assertEqual(EscalationEvent.objects.filter(sla=row, rule=rule).count(), 1)

    def test_escalation_still_fires_once_normally(self):
        r = sla.run_check(dt(3, 16))
        self.assertEqual(r["escalations"], 1)
        self.assertEqual(Notification.objects.filter(event_type="sla_warning").count(), 3)
        self.assertEqual(sla.run_check(dt(3, 16, 30))["escalations"], 0)

    def test_breach_recorded_by_the_other_check_is_not_repeated(self):
        row = self._loaded()
        TicketSLA.objects.filter(pk=row.pk).update(resolution_breached=True, resolution_breached_at=dt(4, 10))  # other check
        status, newly = sla.refresh(row, dt(4, 10))
        self.assertEqual(newly, [])
        self.assertFalse(TicketHistory.objects.filter(ticket=self.t, new_value__endswith="SLA breached").exists())
        self.assertTrue(TicketSLA.objects.get(pk=row.pk).resolution_breached)

    def test_breach_recorded_once_normally(self):
        r = sla.run_check(dt(4, 10))
        self.assertEqual(r["new_breaches"], 1)
        s = TicketSLA.objects.get(ticket=self.t)
        self.assertTrue(s.resolution_breached)
        self.assertEqual(s.resolution_breached_at, dt(4, 10))
        self.assertEqual(TicketHistory.objects.filter(ticket=self.t, new_value="Resolution SLA breached").count(), 1)
        self.assertEqual(sla.run_check(dt(4, 11))["new_breaches"], 0)


# ===================================================================== QUERY-008: visibility query form per engine
from tests.test_visible_tickets_union import VisibilityWorld, previous_rule  # noqa: E402


class VisibilityFormPerEngineTests(VisibilityWorld):
    """PostgreSQL answers requester/creator/assignee visibility with the OR form (20-27 ms instead of 240-330 ms for a
    requester's ticket page at 100,000 tickets, measured 16 Dec 2026); SQLite keeps the UNION form (QUERY-006)."""

    def test_form_matches_the_engine(self):
        sql = str(tservices.visible_tickets(self.req).query).upper()
        if connection.vendor == "postgresql":
            self.assertNotIn("UNION", sql)
        else:
            self.assertIn("UNION", sql)

    def test_same_rows_as_the_rule(self):
        for user in self.limited:
            with self.subTest(user=user.username):
                if user.vendor_id:
                    continue
                self.assertEqual(sorted(tservices.visible_tickets(user).values_list("pk", flat=True)),
                                 sorted(previous_rule(user).values_list("pk", flat=True)))

    def test_id_subquery_same_rows_for_every_person(self):
        for user in self.limited + [self.tm, self.adm, self.sup]:
            with self.subTest(user=user.username):
                self.assertEqual(sorted(Ticket.objects.filter(pk__in=tservices.visible_ticket_ids(user))
                                        .values_list("pk", flat=True)),
                                 sorted(tservices.visible_tickets(user).values_list("pk", flat=True)))

    def test_recent_activity_uses_the_union_sub_query(self):
        """As a sub-query the UNION form is the faster one on PostgreSQL too (4-5 instead of 16-20 ms)."""
        from django.test.utils import CaptureQueriesContext
        from apps.dashboard import services as ds
        with CaptureQueriesContext(connection) as ctx:
            ds.recent_activity(self.req, tservices.visible_tickets(self.req))
        self.assertIn("UNION", ctx.captured_queries[-1]["sql"].upper())
