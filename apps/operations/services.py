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
import subprocess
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

from . import crypto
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
    "purge_notifications": ("Delete old read notifications and expired sign-in sessions", "daily"),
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


POSTGRES_DUMP_NAME = "db.dump"


def postgres_tool(name):
    """Full path of a PostgreSQL client program (pg_dump, pg_restore) or None: PG_BIN_DIR, then PATH, then the usual
    Windows installation folder (newest version first)."""
    exe = name + (".exe" if os.name == "nt" else "")
    configured = getattr(settings, "PG_BIN_DIR", "")
    if configured:
        candidate = Path(configured) / exe
        return str(candidate) if candidate.is_file() else None
    found = shutil.which(name)
    if found:
        return found
    if os.name == "nt":
        roots = sorted(Path(os.environ.get("ProgramFiles", r"C:\Program Files"), "PostgreSQL").glob("*/bin"),
                       key=lambda p: int(p.parent.name) if p.parent.name.isdigit() else 0, reverse=True)
        for root in roots:
            if (root / exe).is_file():
                return str(root / exe)
    return None


def _postgres_command(tool, *args):
    """Run pg_dump/pg_restore against the application's database. The password goes through the environment
    (PGPASSWORD), never on the command line or into a log."""
    path = postgres_tool(tool)
    if not path:
        raise OperationError(f"{tool} was not found. Install the PostgreSQL client tools on this server or set "
                             "PG_BIN_DIR to the folder that contains them (docs/BACKUP_RESTORE.md).")
    db = settings.DATABASES["default"]
    env = dict(os.environ)
    if db.get("PASSWORD"):
        env["PGPASSWORD"] = db["PASSWORD"]
    cmd = [path, "--host", db.get("HOST") or "localhost", "--port", str(db.get("PORT") or 5432),
           "--username", db.get("USER") or "", "--no-password", *args]
    try:
        result = subprocess.run(cmd, env=env, capture_output=True, timeout=getattr(settings, "PG_BACKUP_TIMEOUT", 3600),
                                check=False)
    except subprocess.TimeoutExpired as exc:
        raise OperationError(f"{tool} did not finish within PG_BACKUP_TIMEOUT seconds.") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise OperationError(f"{tool} failed: {detail[-1] if detail else f'exit code {result.returncode}'}")
    return result.stdout


def _dump_postgres(target_path):
    """Consistent snapshot of the PostgreSQL database with pg_dump (custom format, compressed), checked by reading
    its table of contents back with pg_restore --list. Runs while people keep working."""
    db = settings.DATABASES["default"]
    _postgres_command("pg_dump", "--format=custom", "--file", str(target_path), "--dbname", db["NAME"])
    listing = _postgres_command("pg_restore", "--list", str(target_path)).decode("utf-8", "replace")
    tables = sum(1 for line in listing.splitlines() if " TABLE DATA " in line)
    if not tables:
        raise OperationError("The database dump could not be read back (no table data found).")
    return tables


def create_backup(*, include_media=True, keep=None, prefix=BACKUP_PREFIX):
    """Create a backup folder (database copy, media.zip, manifest.json); returns its path.

    SQLite: copy of the live file (db.sqlite3). PostgreSQL (Phase 4, Dec 2026): pg_dump archive (db.dump), restored
    with pg_restore (docs/BACKUP_RESTORE.md). Same media.zip, manifest, checksums and retention for both."""
    engine = connection.vendor
    if engine not in ("sqlite", "postgresql"):
        raise OperationError(f"Backups of a {engine} database are not supported.")
    folder = _new_folder(prefix)
    try:
        if engine == "sqlite":
            db_file = "db.sqlite3"
            _copy_sqlite(folder / db_file)
        else:
            db_file = POSTGRES_DUMP_NAME
            _dump_postgres(folder / db_file)
        files = {db_file: {"sha256": _sha256(folder / db_file), "bytes": (folder / db_file).stat().st_size}}
        media_files = 0
        if include_media:
            media_files = _zip_media(Path(settings.MEDIA_ROOT), folder / "media.zip")
            files["media.zip"] = {"sha256": _sha256(folder / "media.zip"), "bytes": (folder / "media.zip").stat().st_size}
        # Optional at-rest encryption (VAPT F-06). Checksums above cover the real (decrypted) data; the data
        # files are then replaced by <name>.enc. The manifest itself stays readable.
        encrypted = bool(getattr(settings, "BACKUP_ENCRYPTION_KEY", ""))
        if encrypted:
            for name in files:
                plain = folder / name
                crypto.encrypt_file(plain, folder / (name + crypto.ENC_SUFFIX), settings.BACKUP_ENCRYPTION_KEY)
                plain.unlink()
        manifest = {
            "format": 1,
            "created_at": timezone.localtime().isoformat(timespec="seconds"),
            "application": settings.APP_NAME,
            "django": django.get_version(),
            "database": engine,
            "media_included": include_media,
            "media_files": media_files,
            "files": files,
            "encrypted": encrypted,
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


@contextmanager
def open_backup_file(folder, name, manifest):
    """Yield a path to the readable (decrypted, if needed) backup file `name` inside `folder`.

    For a plain backup this is just `folder/name`. For an encrypted backup the matching `<name>.enc` file is
    decrypted into a temporary file that is removed when the context closes.
    """
    folder = Path(folder)
    if manifest.get("encrypted"):
        enc = folder / (name + crypto.ENC_SUFFIX)
        if not enc.exists():
            raise OperationError(f"{name} is missing from the backup.")
        if not getattr(settings, "BACKUP_ENCRYPTION_KEY", ""):
            raise OperationError(
                "This backup is encrypted. Set BACKUP_ENCRYPTION_KEY to the passphrase it was made with."
            )
        fd, tmp = tempfile.mkstemp(prefix="backup-dec-", dir=str(folder))
        os.close(fd)
        try:
            try:
                crypto.decrypt_file(enc, tmp, settings.BACKUP_ENCRYPTION_KEY)
            except crypto.BackupCryptoError as exc:
                raise OperationError(str(exc)) from exc
            yield Path(tmp)
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    else:
        path = folder / name
        if not path.exists():
            raise OperationError(f"{name} is missing from the backup.")
        yield path


def verify_backup(folder):
    """Check the manifest and checksums; returns the manifest or raises OperationError."""
    folder = Path(folder)
    try:
        manifest = json.loads((folder / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise OperationError(f"{folder} is not a backup folder (manifest.json missing or unreadable).") from exc
    for name, info in manifest.get("files", {}).items():
        with open_backup_file(folder, name, manifest) as path:
            if _sha256(path) != info.get("sha256"):
                raise OperationError(f"{name} does not match its checksum - the backup is damaged.")
    if not ({"db.sqlite3", POSTGRES_DUMP_NAME} & set(manifest.get("files", {}))):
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
    if "db.sqlite3" not in manifest.get("files", {}):
        raise OperationError("This is a PostgreSQL backup; restore it with pg_restore (docs/BACKUP_RESTORE.md).")
    safety = create_backup(include_media=True, prefix=PRE_RESTORE_PREFIX)
    if connection.in_atomic_block:
        raise OperationError("Restore cannot run inside a database transaction.")
    with open_backup_file(folder, "db.sqlite3", manifest) as db_path:
        src = sqlite3.connect(str(db_path))
        try:
            src.backup(_live_sqlite())
        finally:
            src.close()
    has_media = manifest.get("media_included") and "media.zip" in manifest.get("files", {})
    if include_media and has_media:
        media_root = Path(settings.MEDIA_ROOT)
        with open_backup_file(folder, "media.zip", manifest) as zip_path, \
                tempfile.TemporaryDirectory(dir=str(media_root.parent)) as tmp:
            with zipfile.ZipFile(zip_path) as zf:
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


def _new_ticket_alert_checks(add):
    """Gaps in the category -> handling department mapping (new-ticket alerts only; docs/NEW_TICKET_NOTIFICATION_RECIPIENTS.md)."""
    from apps.tickets import services as ticket_services
    from apps.tickets.models import Category

    if not getattr(settings, "NEW_TICKET_ALERTS_BY_DEPARTMENT", True):
        add("Tickets", "New-ticket alerts by department", "info",
            "Switched off (NEW_TICKET_ALERTS_BY_DEPARTMENT=False): every ticket assigner receives “New ticket”.")
        return
    active = list(Category.objects.filter(is_active=True).select_related("parent").order_by("parent__name", "name"))
    status = ticket_services.category_handling_status(active)
    unmapped = [c for c in active if status[c.pk]["source"] == "none"]
    attention = [c for c in active if status[c.pk]["needs_attention"]]
    add("Tickets", "Categories without a handling department", "info" if unmapped else "ok",
        f"{len(unmapped)} of {len(active)} active categories and subcategories have no handling department: every ticket "
        "assigner receives “New ticket” for them. Map them on Tickets → Categories." if unmapped else
        "Every active category has a handling department.")
    if attention:
        names = ", ".join(str(c) for c in attention[:10]) + (" …" if len(attention) > 10 else "")
        add("Tickets", "Handling departments without an active ticket assigner", "warn",
            f"{len(attention)} categories: {names}. None of their departments has an active ticket assigner, so every "
            "assigner receives “New ticket” for them. Check the departments of the ticket managers.")


def client_address_check(environ=None):
    """(state, detail) - are visitors' addresses read correctly for the per-address sign-in lockout and the audit log?
    (audit SEC-010, Dec 2026). Behind IIS/nginx every request comes from the proxy's address unless Waitress trusts the
    proxy (WAITRESS_TRUSTED_PROXY) or X-Forwarded-For is read (AUDIT_TRUST_X_FORWARDED_FOR); then 20 failed sign-ins by
    anyone would block every sign-in. The opposite mistake - trusting the header while visitors reach Waitress
    directly - lets anyone fake their address."""
    env = os.environ if environ is None else environ
    trusted_proxy = env.get("WAITRESS_TRUSTED_PROXY", "").strip()
    trust_header = settings.AUDIT_TRUST_X_FORWARDED_FOR
    behind_proxy = bool(getattr(settings, "SECURE_PROXY_SSL_HEADER", None))
    host = env.get("SERVER_HOST", "").strip()
    local = host in {"127.0.0.1", "localhost", "::1"}
    limit = settings.LOGIN_IP_FAILURE_LIMIT
    if behind_proxy and not trusted_proxy and not trust_header:
        return "warn", (f"The server is set up behind a proxy (DJANGO_BEHIND_HTTPS_PROXY) but neither WAITRESS_TRUSTED_PROXY "
                        f"nor AUDIT_TRUST_X_FORWARDED_FOR is set: every visitor has the proxy's address, so {limit} failed "
                        "sign-ins by anyone block every sign-in, and the audit log shows the proxy's address. "
                        "Set WAITRESS_TRUSTED_PROXY to the proxy's address (DEPLOYMENT.md, set-up B).")
    if trust_header and not trusted_proxy and host and not local:
        return "warn", ("AUDIT_TRUST_X_FORWARDED_FOR is on while Waitress listens on the network without a trusted proxy: "
                        "anyone reaching the server directly can fake their address (audit log, per-address lockout). "
                        "Listen on 127.0.0.1 behind the proxy, set WAITRESS_TRUSTED_PROXY, or switch the setting off.")
    if trusted_proxy:
        return "ok", f"Taken from the proxy at {trusted_proxy} (other senders cannot set them)."
    if trust_header:
        return "ok", ("Taken from the entry the proxy adds to X-Forwarded-For; the server only listens on this computer. "
                      "WAITRESS_TRUSTED_PROXY is the recommended setting (DEPLOYMENT.md, set-up B).")
    if local and not settings.DEBUG:
        return "info", ("Taken from the connection. If IIS or nginx forwards requests to this server, set "
                        "WAITRESS_TRUSTED_PROXY to its address so that visitors are told apart.")
    return "ok", "Taken from the connection (no proxy)."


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
    add("Security", "Client addresses (sign-in lockout, audit log)", *client_address_check())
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
    add("Uploads", "Preview size limits", "ok",  # audit SEC-009
        f"Office files are previewed only up to {s.PREVIEW_MAX_PART_MB} MB per part and {s.PREVIEW_MAX_UNZIPPED_MB} MB "
        f"unpacked (PREVIEW_MAX_PART_MB, PREVIEW_MAX_UNZIPPED_MB); at most {s.PREVIEW_MAX_BUILTIN} simplified previews "
        "are prepared at the same time. Larger files can be downloaded.")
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
    if engine == "postgresql":
        add("Data", "Database connections", *_postgres_connection_check())
    add("Data", "Uploaded files", "info", f"{_human_size(_dir_size(s.MEDIA_ROOT))} in the media folder.")
    add("Data", "Free disk space", *_disk_space_check())
    backups = [b for b in list_backups() if b["kind"] == "backup"]
    if not backups:
        add("Data", "Backups", "fail", "No backup found in the backup folder. Run `python manage.py backup` and schedule it daily.")
    else:
        status = job_status("backup")
        add("Data", "Backups", "warn" if status.is_stale else "ok",
            f"{len(backups)} backup(s); newest {backups[0]['name']}. Copy the backup folder to another disk or server.")
    log_ok = Path(s.LOG_DIR).exists() and os.access(s.LOG_DIR, os.W_OK)
    add("Monitoring", "Log files", "ok" if log_ok or not s.LOG_TO_FILES else "fail",
        f"Written to {Path(s.LOG_DIR).name}/{s.LOG_FILE_NAMES[0]} and {s.LOG_FILE_NAMES[1]}"
        + (" (job runner: app-jobs.log, error-jobs.log)." if not s.LOG_FILE_TAG else ".")
        if s.LOG_TO_FILES and log_ok
        else ("Logging to files is switched off." if not s.LOG_TO_FILES else "The log folder is not writable."))
    add("Monitoring", "Error emails", "ok" if s.ADMINS else "info",
        "Server errors are also emailed to the administrators." if s.ADMINS
        else "Not configured (DJANGO_ADMIN_EMAILS). Errors are still written to error.log.")
    _new_ticket_alert_checks(add)
    return checks


DISK_WARN_PERCENT = 10  # Phase 4: warn when the disk holding uploads/backups has less than this much free space


def _disk_space_check():
    """Free space on the disk(s) holding the uploaded files and the backups."""
    worst, parts, seen = None, [], set()
    for label, folder in (("uploads", settings.MEDIA_ROOT), ("backups", settings.BACKUP_DIR)):
        path = Path(folder)
        while not path.exists() and path.parent != path:  # a folder not created yet: look at the disk it will be on
            path = path.parent
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            continue
        device = os.stat(path).st_dev
        if device in seen:
            continue
        seen.add(device)
        percent = usage.free * 100 / usage.total if usage.total else 0
        parts.append(f"{label}: {_human_size(usage.free)} free ({percent:.0f} %)")
        worst = percent if worst is None else min(worst, percent)
    if worst is None:
        return "info", "Could not be determined."
    level = "warn" if worst < DISK_WARN_PERCENT else "ok"
    hint = " Free space or move backups/old exports before the disk fills up." if level == "warn" else ""
    return level, "; ".join(parts) + "." + hint


def _postgres_connection_check():
    """Connections open to this database against PostgreSQL's max_connections (PostgreSQL-only SQL: the numbers
    exist only there, so the ORM cannot ask for them)."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()")
            used = cursor.fetchone()[0]
            cursor.execute("SHOW max_connections")
            limit = int(cursor.fetchone()[0])
    except Exception as exc:  # pragma: no cover - only when the statistics view is not readable
        return "info", f"Could not be read ({exc.__class__.__name__})."
    level = "warn" if used >= limit * 0.8 else "ok"
    return level, (f"{used} of {limit} in use (all applications using this database server count towards the "
                   "limit). Each server process keeps up to SERVER_THREADS connections when DB_CONN_MAX_AGE is set.")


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
