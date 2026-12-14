"""Operations services (Phase 10): job run records, backups and restore, configuration checks.

Nothing here changes business data. Backups copy the SQLite database with SQLite's online-backup API (safe while the
application is running) and zip the media folder; every backup has a manifest with SHA-256 checksums so a restore
can verify the files first.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
import tempfile
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import django
from django.conf import settings
from django.db import connection
from django.utils import timezone

from .models import JobRun

logger = logging.getLogger(__name__)

KEEP_RUNS_PER_JOB = 200
BACKUP_PREFIX = "backup-"
PRE_RESTORE_PREFIX = "pre-restore-"
BACKUP_NAME_RE = re.compile(r"^(backup|pre-restore)-(\d{8}-\d{6})(-\d+)?$")

# Scheduled jobs and how often they should run (shown on the System status page and used by register_tasks.bat).
JOBS = {
    "check_sla": ("SLA check (breaches and escalation alerts)", "every 5 minutes"),
    "send_pending_notifications": ("Send queued / retry failed notification emails", "every 10 minutes"),
    "purge_notifications": ("Delete old read notifications", "daily"),
    "backup": ("Backup of database and uploaded files", "daily"),
}


class OperationError(Exception):
    """A backup or restore could not be done; the message is meant for the operator."""


# ------------------------------------------------------------------ job runs
@contextmanager
def record_job(name, source=JobRun.Source.SCHEDULED):
    """Record one run of a job: `with record_job("check_sla") as run: ... run.message = "..."`.

    The row is saved before the work starts (status "running") and updated afterwards; an exception marks the run
    as failed and is re-raised.
    """
    run = JobRun.objects.create(name=name, source=source, started_at=timezone.now())
    try:
        yield run
    except Exception as exc:
        run.status = JobRun.Status.FAILED
        run.message = (run.message or f"{type(exc).__name__}: {exc}")[:500]
        run.finished_at = timezone.now()
        run.save(update_fields=["status", "message", "finished_at", "updated_at"])
        raise
    else:
        run.status = JobRun.Status.OK
        run.message = (run.message or "")[:500]
        run.finished_at = timezone.now()
        run.save(update_fields=["status", "message", "finished_at", "updated_at"])
    finally:
        _prune_runs(name)


def _prune_runs(name):
    old = JobRun.objects.filter(name=name).order_by("-started_at", "-id").values_list("pk", flat=True)[KEEP_RUNS_PER_JOB:]
    ids = list(old)
    if ids:
        JobRun.objects.filter(pk__in=ids).delete()


@dataclass
class JobStatus:
    name: str
    title: str
    schedule: str
    last_run: JobRun | None
    last_ok: JobRun | None
    stale_after: int  # minutes

    @property
    def is_stale(self):
        if self.last_ok is None:
            return True
        return timezone.now() - self.last_ok.started_at > timedelta(minutes=self.stale_after)

    @property
    def state(self):
        if self.last_run is None:
            return "never"
        if self.last_run.status == JobRun.Status.FAILED:
            return "failed"
        return "stale" if self.is_stale else "ok"


def job_statuses():
    stale = getattr(settings, "JOB_STALE_MINUTES", {})
    rows = []
    for name, (title, schedule) in JOBS.items():
        runs = JobRun.objects.filter(name=name).exclude(status=JobRun.Status.RUNNING)
        rows.append(JobStatus(name=name, title=title, schedule=schedule, last_run=runs.first(),
                              # only scheduled runs prove the schedule works (a manual "Run now" does not)
                              last_ok=runs.filter(status=JobRun.Status.OK, source=JobRun.Source.SCHEDULED).first(),
                              stale_after=stale.get(name, 60)))
    return rows


def job_status(name):
    return next(s for s in job_statuses() if s.name == name)


# ------------------------------------------------------------------ backups
def _is_sqlite():
    return connection.vendor == "sqlite"


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def backup_root():
    root = Path(settings.BACKUP_DIR)
    root.mkdir(parents=True, exist_ok=True)
    return root


def _new_folder(prefix):
    stamp = timezone.localtime().strftime("%Y%m%d-%H%M%S")
    folder = backup_root() / f"{prefix}{stamp}"
    n = 1
    while folder.exists():  # two backups in the same second
        n += 1
        folder = backup_root() / f"{prefix}{stamp}-{n}"
    folder.mkdir(parents=True)
    return folder


def _live_sqlite():
    """The application's own SQLite connection (works for the database file and for the in-memory test database)."""
    connection.ensure_connection()
    return connection.connection


def _copy_sqlite(target_path):
    """Copy the live database with SQLite's online-backup API (consistent even while others write)."""
    if connection.in_atomic_block:
        # Since Dec 2026 transactions start with BEGIN IMMEDIATE (write lock): copying inside one would wait forever.
        raise OperationError("A backup cannot run inside a database transaction; use the backup command.")
    dst = sqlite3.connect(str(target_path))
    try:
        _live_sqlite().backup(dst)
        # The live database may use WAL; the backup is always one self-contained file (no -wal/-shm companions).
        dst.execute("PRAGMA journal_mode=DELETE")
        result = dst.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        dst.close()
    if result != "ok":
        raise OperationError(f"The database copy failed its integrity check: {result}")


def _zip_media(media_root, target_zip):
    count = 0
    with zipfile.ZipFile(target_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if media_root.exists():
            for path in sorted(media_root.rglob("*")):
                rel = path.relative_to(media_root)
                if rel.parts and rel.parts[0] == "previews":  # converted attachment previews: rebuilt on demand
                    continue
                if path.is_file():
                    zf.write(path, path.relative_to(media_root).as_posix())
                    count += 1
    return count


def _row_counts():
    from django.apps import apps as django_apps

    counts = {}
    for label in ("accounts.User", "tickets.Ticket", "incidents.Incident", "vendors.Vendor", "vendors.VendorDocument",
                  "knowledge_base.KBArticle", "audit_logs.AuditLog"):
        counts[label] = django_apps.get_model(label).objects.count()
    return counts


def _latest_migrations():
    from django.db.migrations.recorder import MigrationRecorder

    latest = {}
    for app, name in MigrationRecorder.Migration.objects.values_list("app", "name").order_by("app", "name"):
        latest[app] = name
    return latest


def create_backup(*, include_media=True, keep=None, prefix=BACKUP_PREFIX):
    """Create a backup folder (database copy, media.zip, manifest.json); returns its path."""
    if not _is_sqlite():
        raise OperationError("The backup command copies the SQLite database. For PostgreSQL use pg_dump "
                             "(see docs/BACKUP_RESTORE.md).")
    folder = _new_folder(prefix)
    try:
        _copy_sqlite(folder / "db.sqlite3")
        files = {"db.sqlite3": {"sha256": _sha256(folder / "db.sqlite3"), "bytes": (folder / "db.sqlite3").stat().st_size}}
        media_files = 0
        if include_media:
            media_files = _zip_media(Path(settings.MEDIA_ROOT), folder / "media.zip")
            files["media.zip"] = {"sha256": _sha256(folder / "media.zip"), "bytes": (folder / "media.zip").stat().st_size}
        manifest = {
            "format": 1,
            "created_at": timezone.localtime().isoformat(timespec="seconds"),
            "application": settings.APP_NAME,
            "django": django.get_version(),
            "database": "sqlite",
            "media_included": include_media,
            "media_files": media_files,
            "files": files,
            "row_counts": _row_counts(),
            "migrations": _latest_migrations(),
        }
        (folder / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    except Exception:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    if prefix == BACKUP_PREFIX:
        apply_retention(settings.BACKUP_KEEP if keep is None else keep)
    logger.info("Backup created in %s", folder)
    return folder


def list_backups():
    """Backups (newest first) as dicts: path, name, created, size, manifest (or None if unreadable)."""
    root = Path(settings.BACKUP_DIR)
    if not root.exists():
        return []
    rows = []
    for folder in root.iterdir():
        match = BACKUP_NAME_RE.match(folder.name)
        if not (folder.is_dir() and match):
            continue
        manifest = None
        try:
            manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        size = sum(p.stat().st_size for p in folder.glob("*") if p.is_file())
        rows.append({"path": folder, "name": folder.name, "size": size, "manifest": manifest,
                     "sort_key": (match.group(2), int((match.group(3) or "-1")[1:])),
                     "created": manifest.get("created_at") if manifest else "",
                     "kind": "pre-restore" if folder.name.startswith(PRE_RESTORE_PREFIX) else "backup"})
    rows.sort(key=lambda r: r["sort_key"], reverse=True)
    return rows


def apply_retention(keep):
    """Delete the oldest regular backups so that `keep` remain (pre-restore safety copies are never deleted)."""
    if keep is None or keep < 1:
        return []
    regular = [b for b in list_backups() if b["kind"] == "backup" and b["manifest"]]
    removed = []
    for b in regular[keep:]:
        shutil.rmtree(b["path"], ignore_errors=True)
        removed.append(b["name"])
    return removed


def verify_backup(folder):
    """Check the manifest and checksums; returns the manifest or raises OperationError."""
    folder = Path(folder)
    try:
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OperationError(f"{folder} is not a backup folder (manifest.json missing or unreadable).") from exc
    for name, info in manifest.get("files", {}).items():
        path = folder / name
        if not path.exists():
            raise OperationError(f"{name} is missing from the backup.")
        if _sha256(path) != info.get("sha256"):
            raise OperationError(f"{name} does not match its checksum - the backup is damaged.")
    if "db.sqlite3" not in manifest.get("files", {}):
        raise OperationError("The backup has no database file.")
    return manifest


def restore_backup(folder, *, include_media=True):
    """Restore the database (and media) from a verified backup. Makes a pre-restore safety copy first.

    Stop the application server before restoring. Returns the safety-copy folder.
    """
    if not _is_sqlite():
        raise OperationError("Restore is only available for SQLite. For PostgreSQL use pg_restore (docs/BACKUP_RESTORE.md).")
    folder = Path(folder)
    manifest = verify_backup(folder)
    safety = create_backup(include_media=True, prefix=PRE_RESTORE_PREFIX)
    if connection.in_atomic_block:
        raise OperationError("Restore cannot run inside a database transaction.")
    src = sqlite3.connect(str(folder / "db.sqlite3"))
    try:
        src.backup(_live_sqlite())
    finally:
        src.close()
    if include_media and manifest.get("media_included") and (folder / "media.zip").exists():
        media_root = Path(settings.MEDIA_ROOT)
        with tempfile.TemporaryDirectory(dir=str(media_root.parent)) as tmp:
            with zipfile.ZipFile(folder / "media.zip") as zf:
                for member in zf.namelist():  # refuse paths that would escape the media folder
                    target = (Path(tmp) / member).resolve()
                    if not str(target).startswith(str(Path(tmp).resolve())):
                        raise OperationError(f"Unsafe path in media.zip: {member}")
                zf.extractall(tmp)
            if media_root.exists():
                shutil.rmtree(media_root)
            shutil.copytree(tmp, media_root)
    logger.warning("Database restored from %s (safety copy: %s)", folder, safety)
    return safety


# ------------------------------------------------------------------ configuration checks
@dataclass
class Check:
    area: str
    title: str
    state: str  # ok | warn | fail | info
    detail: str


def _dir_size(path):
    path = Path(path)
    if not path.exists():
        return 0
    return sum(p.stat().st_size for p in path.rglob("*") if p.is_file())


def configuration_checks():
    """Plain-language checks of the production settings. Never shows secret values."""
    s = settings
    checks = []
    add = lambda area, title, state, detail: checks.append(Check(area, title, state, detail))  # noqa: E731

    add("Security", "Debug mode", "fail" if s.DEBUG else "ok",
        "DEBUG is on: error pages show internal details. Turn it off (DJANGO_DEBUG=False) before others use the system."
        if s.DEBUG else "DEBUG is off.")
    add("Security", "Secret key", "ok" if len(s.SECRET_KEY) >= 40 else "fail",
        "A long random key is set." if len(s.SECRET_KEY) >= 40 else "The secret key is short; generate a new one.")
    local = {"127.0.0.1", "localhost", "::1"}
    hosts = set(s.ALLOWED_HOSTS)
    add("Security", "Allowed host names", "fail" if "*" in hosts else ("info" if hosts <= local else "ok"),
        "'*' accepts any host name; list the real server names." if "*" in hosts
        else ("Only this computer can open the site." if hosts <= local else "Set to: " + ", ".join(sorted(hosts))))
    https = s.SECURE_SSL_REDIRECT or getattr(s, "SECURE_PROXY_SSL_HEADER", None)
    add("Security", "HTTPS", "ok" if https else "warn",
        "HTTPS is enforced." if https else "Not enforced. Fine on one computer; for network use put the site behind HTTPS "
        "(docs/DEPLOYMENT.md).")
    add("Security", "Secure cookies", "ok" if s.SESSION_COOKIE_SECURE else "warn",
        "Session and CSRF cookies are sent over HTTPS only." if s.SESSION_COOKIE_SECURE
        else "Cookies may travel over plain HTTP (expected while DEBUG is on or without HTTPS).")
    add("Security", "Sign-in lockout", "ok" if s.LOGIN_FAILURE_LIMIT else "warn",
        f"{s.LOGIN_FAILURE_LIMIT} failures per account or {s.LOGIN_IP_FAILURE_LIMIT} per address lock sign-in for "
        f"{s.LOGIN_LOCKOUT_MINUTES} minutes." if s.LOGIN_FAILURE_LIMIT else "Lockout is switched off.")
    add("Security", "Idle sign-out", "ok" if s.SESSION_IDLE_TIMEOUT_MINUTES else "info",
        f"After {s.SESSION_IDLE_TIMEOUT_MINUTES} minutes without activity." if s.SESSION_IDLE_TIMEOUT_MINUTES
        else "Off (sessions last up to 8 hours or until the browser closes).")
    admin_default = s.ADMIN_URL == "admin/"
    add("Security", "Django admin site", "ok" if (s.ADMIN_SUPERUSER_ONLY and not admin_default) else "info",
        ("Superusers only" if s.ADMIN_SUPERUSER_ONLY else "Staff users with admin permissions")
        + (", at the default address /admin/." if admin_default else ", at a custom address."))
    from apps.common.previews import libreoffice

    soffice = libreoffice()
    add("Uploads", "Attachment preview of Word, Excel and PowerPoint", "ok" if soffice else "info",
        f"Exact previews: LibreOffice found ({soffice})." if soffice
        else "LibreOffice not found (PREVIEW_LIBREOFFICE): Word/Excel/PowerPoint previews are simplified and old "
             ".doc/.ppt files cannot be previewed. Install LibreOffice on the server for exact previews.")
    add("Uploads", "Virus scan", "ok" if s.UPLOAD_SCAN_COMMAND else "info",
        "Every upload is scanned before it is stored." if s.UPLOAD_SCAN_COMMAND
        else "Not configured (UPLOAD_SCAN_COMMAND). Files are still type-checked and only downloaded as attachments.")
    add("Uploads", "Old Office formats (.doc, .xls, .ppt)", "info" if s.UPLOAD_ALLOW_LEGACY_OFFICE else "ok",
        "Allowed. They can contain macros; set UPLOAD_ALLOW_LEGACY_OFFICE=False to refuse them."
        if s.UPLOAD_ALLOW_LEGACY_OFFICE else "Refused.")
    console = "console" in s.EMAIL_BACKEND or "locmem" in s.EMAIL_BACKEND
    from apps.reports.exporters import bangla_font_status
    fonts, shaping = bangla_font_status()
    add("Reports", "Bangla text in PDF reports", "ok" if fonts and shaping else "fail",
        "Bangla is printed in the bundled Hind Siliguri font and shaped correctly." if fonts and shaping else
        ("The shaping library is missing: Bangla letters print, but joined letters and vowel signs are wrong. "
         "Run `python -m pip install -r requirements.txt` (installs uharfbuzz)." if fonts else
         "The Bangla font files in apps/reports/fonts are missing or unreadable: Bangla prints as empty boxes. "
         "Restore them from the release ZIP."))
    add("Email", "Mail delivery", "warn" if console else "ok",
        "Emails are only printed in the server window (console backend); configure SMTP to send them."
        if console else "SMTP is configured.")
    add("Email", "Sending mode", "ok" if s.NOTIFICATION_EMAIL_MODE == "queue" else "info",
        "Queued: the scheduled job sends emails, users never wait for the mail server."
        if s.NOTIFICATION_EMAIL_MODE == "queue" else
        ("Immediate: emails are sent in the background right after saving; any not sent when the server stops are "
         "sent by the scheduled job." if getattr(s, "NOTIFICATION_EMAIL_BACKGROUND", False)
         else "Immediate: emails are sent while the page is saving."))
    engine = connection.vendor
    add("Data", "Database", "info" if engine == "sqlite" else "ok",
        f"SQLite ({_human_size(Path(s.DATABASES['default']['NAME']).stat().st_size) if engine == 'sqlite' and Path(s.DATABASES['default']['NAME']).exists() else '-'}). "
        "Suits one server with a modest number of users; PostgreSQL is supported (docs/POSTGRESQL.md)."
        if engine == "sqlite" else f"{engine.capitalize()}.")
    if engine == "sqlite":
        add("Data", "Simultaneous saves", *_sqlite_write_check())
    add("Data", "Uploaded files", "info", f"{_human_size(_dir_size(s.MEDIA_ROOT))} in the media folder.")
    backups = [b for b in list_backups() if b["kind"] == "backup"]
    if not backups:
        add("Data", "Backups", "fail", "No backup found in the backup folder. Run `python manage.py backup` and schedule it daily.")
    else:
        status = job_status("backup")
        add("Data", "Backups", "warn" if status.is_stale else "ok",
            f"{len(backups)} backup(s); newest {backups[0]['name']}. Copy the backup folder to another disk or server.")
    log_ok = Path(s.LOG_DIR).exists() and os.access(s.LOG_DIR, os.W_OK)
    add("Monitoring", "Log files", "ok" if log_ok or not s.LOG_TO_FILES else "fail",
        f"Written to {Path(s.LOG_DIR).name}/app.log and error.log." if s.LOG_TO_FILES and log_ok
        else ("Logging to files is switched off." if not s.LOG_TO_FILES else "The log folder is not writable."))
    add("Monitoring", "Error emails", "ok" if s.ADMINS else "info",
        "Server errors are also emailed to the administrators." if s.ADMINS
        else "Not configured (DJANGO_ADMIN_EMAILS). Errors are still written to error.log.")
    return checks


def _sqlite_write_check():
    """(state, detail) for how the live SQLite connection handles saves at the same moment (Dec 2026 fix)."""
    with connection.cursor() as cursor:
        mode = cursor.execute("PRAGMA journal_mode").fetchone()[0].lower()
        wait_ms = cursor.execute("PRAGMA busy_timeout").fetchone()[0]
    wait = f"a save waits up to {wait_ms // 1000} s for another one"
    if mode == "wal":
        return "ok", f"WAL journal: reading never blocks saving; {wait}."
    if mode == "memory":  # test database
        return "info", f"In-memory database; {wait}."
    return "info", (f"Journal mode {mode.upper()}: {wait}. WAL (SQLITE_JOURNAL_MODE=wal) is faster when several people "
                    "work at once, if db.sqlite3 is on a local disk.")


def _human_size(n):
    for unit in ("bytes", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "bytes" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} bytes"
