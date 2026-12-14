"""SQLite: saves at the same moment no longer fail with "database is locked" (UI/UX audit H3, Dec 2026).

Cause: `DATABASES` had no OPTIONS - default 5 s busy timeout and *deferred* transactions. A transaction that first
reads and then writes holds a read lock; when two of them try to upgrade to the write lock at once SQLite refuses one
immediately (the timeout does not help), so the request failed with a server error. Measured on the QA server
(development server): 57 of 60 simultaneous sign-ins and 37 of 40 simultaneous comments failed.
Fix (config/settings.py): `transaction_mode: IMMEDIATE` (write lock taken at BEGIN, waiting is safe),
`timeout` = SQLITE_TIMEOUT (default 20 s), `PRAGMA journal_mode` = SQLITE_JOURNAL_MODE (default WAL; `delete` for a
database on a network share). Backups stay single files (journal mode DELETE in the copy). After the fix: 0 errors
in the same bursts (Waitress: 120 sign-ins and 80 comments, all saved).
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from django.conf import settings
from django.db import connection
from django.db.backends.sqlite3.base import DatabaseWrapper
from django.test import SimpleTestCase, TestCase, TransactionTestCase

ROOT = Path(settings.BASE_DIR)
SQLITE = settings.DATABASES["default"]["ENGINE"].endswith("sqlite3")


def wrapper(path, **options):
    """A separate Django SQLite connection to `path` with the given OPTIONS (like a second server thread)."""
    cfg = dict(settings.DATABASES["default"]) if SQLITE else {"ENGINE": "django.db.backends.sqlite3"}
    cfg.update(NAME=str(path), OPTIONS=options, TEST={}, ATOMIC_REQUESTS=False, AUTOCOMMIT=True, CONN_MAX_AGE=0,
               CONN_HEALTH_CHECKS=False, TIME_ZONE=None, USER="", PASSWORD="", HOST="", PORT="")
    return DatabaseWrapper(cfg, alias=f"burst-{threading.get_ident()}")


def burst(path, options, workers=12):
    """Each worker: read the counter, then write it back + 1, in one transaction - all starting together."""
    errors, barrier = [], threading.Barrier(workers, timeout=30)

    def work():
        db = wrapper(path, **options)
        try:
            db.ensure_connection()
            barrier.wait()
            with _Atomic(db):
                cur = db.cursor()
                n = cur.execute("SELECT n FROM counter").fetchone()[0]
                cur.execute("UPDATE counter SET n = %s", [n + 1])
        except Exception as exc:  # noqa: BLE001 - we count every failure
            errors.append(str(exc))
        finally:
            db.close()
    threads = [threading.Thread(target=work) for _ in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    value = sqlite3.connect(str(path)).execute("SELECT n FROM counter").fetchone()[0]
    return errors, value


class _Atomic:
    """What `transaction.atomic()` does on SQLite, for a stand-alone wrapper: an explicit BEGIN in the configured
    transaction_mode (BEGIN / BEGIN IMMEDIATE), then COMMIT or ROLLBACK."""

    def __init__(self, db):
        self.db = db

    def __enter__(self):
        self.db._start_transaction_under_autocommit()

    def __exit__(self, exc_type, exc, tb):
        if exc_type:
            self.db.connection.rollback()
        else:
            self.db.connection.commit()


@unittest.skipUnless(SQLITE, "SQLite-only settings")
class SettingsTests(SimpleTestCase):
    def test_options(self):
        options = settings.DATABASES["default"]["OPTIONS"]
        self.assertEqual(options["transaction_mode"], "IMMEDIATE")
        self.assertEqual(options["timeout"], 20)
        self.assertEqual(options["init_command"], "PRAGMA journal_mode=wal;")

    def test_env_values_are_checked(self):
        def run(**env):
            full = {**os.environ, "DB_ENGINE": "sqlite", **env}
            return subprocess.run([sys.executable, "-c", "import django, os; os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings'); django.setup(); from django.conf import settings; print(settings.DATABASES['default']['OPTIONS'])"],
                                  cwd=ROOT, env=full, capture_output=True, text=True)
        ok = run(SQLITE_TIMEOUT="45", SQLITE_JOURNAL_MODE="delete")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("'timeout': 45", ok.stdout)
        self.assertIn("journal_mode=delete", ok.stdout)
        bad = run(SQLITE_JOURNAL_MODE="truncate")
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("SQLITE_JOURNAL_MODE must be 'wal' or 'delete'", bad.stderr)
        bad = run(SQLITE_TIMEOUT="0")
        self.assertIn("SQLITE_TIMEOUT must be at least 1", bad.stderr)

    def test_env_examples_document_the_settings(self):
        for name in (".env.example", ".env.production.example"):
            text = (ROOT / name).read_text(encoding="utf-8")
            self.assertIn("SQLITE_TIMEOUT=", text, name)
            self.assertIn("SQLITE_JOURNAL_MODE=", text, name)
        self.assertIn("*.sqlite3-wal", (ROOT / ".gitignore").read_text(encoding="utf-8"))


class ConcurrentWriteTests(SimpleTestCase):
    """Real database files and real threads (the test database itself is in memory)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "burst.sqlite3"
        con = sqlite3.connect(str(self.path))
        con.execute("CREATE TABLE counter (n INTEGER)")
        con.execute("INSERT INTO counter VALUES (0)")
        con.commit()
        con.close()

    def tearDown(self):
        self.tmp.cleanup()

    def test_old_settings_fail(self):
        """Control, deterministic (no timing): with deferred transactions (the old default) two requests that both read
        and then write cannot both get the write lock - the second fails with "database is locked"."""
        from django.db import OperationalError

        a, b = wrapper(self.path, timeout=0.2), wrapper(self.path, timeout=0.2)
        a.ensure_connection()
        b.ensure_connection()
        a.cursor().execute("BEGIN")
        a.cursor().execute("SELECT n FROM counter")
        b.cursor().execute("BEGIN")
        b.cursor().execute("SELECT n FROM counter")
        a.cursor().execute("UPDATE counter SET n = n + 1")  # a gets the write lock
        with self.assertRaisesMessage(OperationalError, "database is locked"):
            b.cursor().execute("UPDATE counter SET n = n + 1")  # b cannot - its request would fail
        b.connection.rollback()  # the failed request ends; only then can a finish
        a.connection.commit()
        a.close()
        b.close()
        self.assertEqual(sqlite3.connect(str(self.path)).execute("SELECT n FROM counter").fetchone()[0], 1)

    def test_immediate_transactions_queue_instead(self):
        """With IMMEDIATE the second transaction waits at BEGIN until the first commits, then succeeds."""
        a = wrapper(self.path, timeout=20, transaction_mode="IMMEDIATE")
        a.ensure_connection()
        a._start_transaction_under_autocommit()  # BEGIN IMMEDIATE: holds the write lock
        a.cursor().execute("UPDATE counter SET n = n + 1")
        done = []

        def second():
            b = wrapper(self.path, timeout=20, transaction_mode="IMMEDIATE")
            try:
                b.ensure_connection()
                with _Atomic(b):  # waits here until a commits
                    n = b.cursor().execute("SELECT n FROM counter").fetchone()[0]
                    b.cursor().execute("UPDATE counter SET n = %s", [n + 1])
                done.append("ok")
            except Exception as exc:  # noqa: BLE001
                done.append(str(exc))
            finally:
                b.close()
        t = threading.Thread(target=second)
        t.start()
        t.join(0.3)
        self.assertTrue(t.is_alive(), "the second transaction should be waiting, not failing")
        a.connection.commit()
        a.close()
        t.join(20)
        self.assertEqual(done, ["ok"])
        self.assertEqual(sqlite3.connect(str(self.path)).execute("SELECT n FROM counter").fetchone()[0], 2)

    def test_first_connection_switches_the_file_to_wal(self):
        """Switching the journal needs a moment of exclusive access; it happens once (the mode is stored in the
        file). Deployment runs `manage.py migrate` before the server starts, so that first connection does it."""
        self.assertEqual(sqlite3.connect(str(self.path)).execute("PRAGMA journal_mode").fetchone()[0], "delete")
        db = wrapper(self.path, timeout=20, transaction_mode="IMMEDIATE", init_command="PRAGMA journal_mode=wal;")
        db.ensure_connection()
        db.close()
        self.assertEqual(sqlite3.connect(str(self.path)).execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_new_settings_never_fail(self):
        options = {"timeout": 20, "transaction_mode": "IMMEDIATE", "init_command": "PRAGMA journal_mode=wal;"}
        con = sqlite3.connect(str(self.path))  # as after `migrate`: the file is already in WAL mode
        con.execute("PRAGMA journal_mode=wal")
        con.close()
        for _ in range(3):
            errors, _value = burst(self.path, options)
            self.assertEqual(errors, [])
        self.assertEqual(sqlite3.connect(str(self.path)).execute("SELECT n FROM counter").fetchone()[0], 36)
        db = wrapper(self.path, **options)
        self.assertEqual(db.cursor().execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(db.cursor().execute("PRAGMA busy_timeout").fetchone()[0], 20000)
        db.close()

    def test_delete_journal_mode_also_safe(self):
        errors, value = burst(self.path, {"timeout": 20, "transaction_mode": "IMMEDIATE",
                                          "init_command": "PRAGMA journal_mode=delete;"})
        self.assertEqual((errors, value), ([], 12))


@unittest.skipUnless(SQLITE, "SQLite backups")
class BackupTests(TransactionTestCase):
    """Like the real backup command: outside a transaction (see test_phase10.BackupRestoreTests)."""

    def test_backup_copy_is_one_self_contained_file(self):
        from apps.operations.services import _copy_sqlite

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "db.sqlite3"
            _copy_sqlite(target)
            con = sqlite3.connect(str(target))
            self.assertEqual(con.execute("PRAGMA journal_mode").fetchone()[0], "delete")
            self.assertEqual(con.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            con.close()
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()), ["db.sqlite3"])

    def test_backup_inside_a_transaction_is_refused_not_hung(self):
        from django.db import transaction

        from apps.operations.services import OperationError, _copy_sqlite

        with tempfile.TemporaryDirectory() as tmp, transaction.atomic():
            with self.assertRaisesMessage(OperationError, "cannot run inside a database transaction"):
                _copy_sqlite(Path(tmp) / "db.sqlite3")


@unittest.skipUnless(SQLITE, "SQLite status check")
class StatusTests(TestCase):
    def test_system_status_shows_the_write_settings(self):
        from apps.operations.services import configuration_checks

        check = next(c for c in configuration_checks() if c.title == "Simultaneous saves")
        self.assertIn("waits up to 20 s", check.detail)
        self.assertEqual(connection.cursor().execute("PRAGMA busy_timeout").fetchone()[0], 20000)
