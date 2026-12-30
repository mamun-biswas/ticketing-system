"""Django settings. Environment-specific values come from environment variables / .env."""
import mimetypes
import os
import re
import sys
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def env_bool(name, default=False):
    value = os.environ.get(name, "").strip().lower()
    if value == "":
        return default
    return value in {"1", "true", "yes", "on"}


def env_list(name, default=""):
    return [v.strip() for v in os.environ.get(name, default).split(",") if v.strip()]


def env_int(name, default):
    value = os.environ.get(name, "").strip()
    try:
        return int(value) if value else default
    except ValueError as exc:
        raise ImproperlyConfigured(f"{name} must be a whole number.") from exc


SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")
if not SECRET_KEY:
    raise ImproperlyConfigured(
        "DJANGO_SECRET_KEY is not set. Run setup.bat (or scripts/init_env.py) to create .env."
    )

# Older keys that are still accepted for signed data (sessions, password-reset tokens) while rotating the key.
SECRET_KEY_FALLBACKS = env_list("DJANGO_SECRET_KEY_FALLBACKS")

DEBUG = env_bool("DJANGO_DEBUG", False)
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "127.0.0.1,localhost")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Project apps (see docs/ARCHITECTURE.md)
    "apps.accounts",
    "apps.dashboard",
    "apps.tickets",
    "apps.vendors",
    "apps.sla",
    "apps.incidents",
    "apps.knowledge_base",
    "apps.notifications",
    "apps.reports",
    "apps.audit_logs",
    "apps.operations",
]

# Sign-in: our backend adds lockout after repeated failures and blocks staff of inactive vendors (Phase 10).
AUTHENTICATION_BACKENDS = ["apps.accounts.backends.HardenedModelBackend"]

AUTH_USER_MODEL = "accounts.User"

MIDDLEWARE = [
    # First, so it times everything below it; off unless SLOW_REQUEST_MS is set (Phase 4 monitoring).
    "apps.common.middleware.SlowRequestLogMiddleware",
    "django.middleware.security.SecurityMiddleware",
    # Serves /static/ efficiently in production (compressed, cached); no separate web server needed.
    "whitenoise.middleware.WhiteNoiseMiddleware",
    # Content-Security-Policy on every page (audit SEC-002); CSP_MODE below.
    "apps.common.middleware.ContentSecurityPolicyMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "apps.accounts.middleware.IdleSessionTimeoutMiddleware",
    # After an administrator set the password: nothing else before the person chose an own one (audit SEC-015).
    "apps.accounts.middleware.PasswordChangeRequiredMiddleware",
    # Keep last: one transaction around the view for saving requests only (see the module docstring).
    "apps.common.middleware.WriteRequestTransactionMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "apps.notifications.context_processors.unread_notifications",
                "apps.common.context_processors.navigation",
                "apps.common.context_processors.branding",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# --- Database: SQLite for development, PostgreSQL-compatible (no DB-specific SQL in code)
DB_ENGINE = os.environ.get("DB_ENGINE", "sqlite").strip().lower()
if DB_ENGINE == "postgresql":
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.environ.get("DB_NAME", ""),
            "USER": os.environ.get("DB_USER", ""),
            "PASSWORD": os.environ.get("DB_PASSWORD", ""),
            "HOST": os.environ.get("DB_HOST", "localhost"),
            "PORT": os.environ.get("DB_PORT", "5432"),
            # Phase 4 (Dec 2026): DB_CONN_MAX_AGE > 0 keeps each server thread's connection open between requests
            # (0 = a new connection per request, as before). Connections in use = server processes x SERVER_THREADS
            # + job runner + tools; keep that below PostgreSQL's max_connections. Health checks replace broken ones.
            "CONN_MAX_AGE": max(0, env_int("DB_CONN_MAX_AGE", 0)),
            "CONN_HEALTH_CHECKS": True,
            # Give up after DB_CONNECT_TIMEOUT seconds when the database server cannot be reached (instead of waiting).
            "OPTIONS": {"connect_timeout": max(1, env_int("DB_CONNECT_TIMEOUT", 10))},
        }
    }
elif DB_ENGINE == "sqlite":
    # Several people saving at the same moment (Dec 2026 fix): SQLite allows one writer at a time. Without these
    # options a second writer waited at most 5 s inside a read transaction and then failed with "database is locked"
    # (an error page). Now: writers queue for up to SQLITE_TIMEOUT seconds; IMMEDIATE transactions take the write lock
    # at the start, so a waiting transaction never has to give up half-way; WAL lets readers continue while one
    # connection writes. Use SQLITE_JOURNAL_MODE=delete only if the database file is on a network share (WAL needs
    # the file on a local disk of the server).
    SQLITE_TIMEOUT = env_int("SQLITE_TIMEOUT", 20)
    SQLITE_JOURNAL_MODE = os.environ.get("SQLITE_JOURNAL_MODE", "wal").strip().lower() or "wal"
    if SQLITE_JOURNAL_MODE not in ("wal", "delete"):
        raise ImproperlyConfigured("SQLITE_JOURNAL_MODE must be 'wal' or 'delete'.")
    if SQLITE_TIMEOUT < 1:
        raise ImproperlyConfigured("SQLITE_TIMEOUT must be at least 1 (seconds).")
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "db.sqlite3",
            "OPTIONS": {
                "timeout": SQLITE_TIMEOUT,
                "transaction_mode": "IMMEDIATE",
                "init_command": f"PRAGMA journal_mode={SQLITE_JOURNAL_MODE};",
            },
        }
    }
else:
    raise ImproperlyConfigured("DB_ENGINE must be 'sqlite' or 'postgresql'.")

# Saving requests (POST/PUT/PATCH/DELETE) run in one transaction - a change and its audit entry are saved together or
# not at all - through apps.common.middleware.WriteRequestTransactionMiddleware (last in MIDDLEWARE). Page views run
# without a request transaction, so they no longer wait for SQLite's write lock (technical audit ARCH-001, Dec 2026).
DATABASES["default"]["ATOMIC_REQUESTS"] = False

# Minimum password length for every password set in the application (new user, password change, reset by an
# administrator). Owner decision Dec 2026: 8 characters (was 10). The other validators still apply.
# (VAPT F-05 noted 12 as an option; the owner chose to keep 8.)
PASSWORD_MIN_LENGTH = 8

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
     "OPTIONS": {"min_length": PASSWORD_MIN_LENGTH}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = os.environ.get("DJANGO_TIME_ZONE", "Asia/Dhaka")
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATICFILES_DIRS = [BASE_DIR / "static"]
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    # Compressed copies are made by `collectstatic` (run_production.bat does this); the file names stay the same,
    # so `{% asset %}` fingerprints keep working.
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedStaticFilesStorage"},
}
# Development: serve straight from static/ (no collectstatic needed). Production: from staticfiles/.
WHITENOISE_USE_FINDERS = DEBUG
WHITENOISE_AUTOREFRESH = DEBUG

# Uploads are never served directly; protected download views come with the phases that add files.
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"
FILE_UPLOAD_MAX_MEMORY_SIZE = 5 * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024
MAX_UPLOAD_SIZE_BYTES = 10 * 1024 * 1024  # validate_upload's fallback when a caller gives no limit (no caller does now)
# Vendor documents: size per file (owner request 14 Dec 2026: 25 MB, was 10 MB = MAX_UPLOAD_SIZE_BYTES).
VENDOR_DOCUMENT_MAX_BYTES = env_int("VENDOR_DOCUMENT_MAX_MB", 25) * 1024 * 1024
# Ticket attachments (new ticket and comments): per-file limit and files per submission.
TICKET_ATTACHMENT_MAX_BYTES = env_int("TICKET_ATTACHMENT_MAX_MB", 25) * 1024 * 1024
TICKET_ATTACHMENT_MAX_FILES = env_int("TICKET_ATTACHMENT_MAX_FILES", 10)
# New ticket "Requester": up to this many people the whole list is in the page; above it the list searches as you type
# (audit QUERY-004, Dec 2026).
REQUESTER_CHOICES_INLINE_MAX = env_int("REQUESTER_CHOICES_INLINE_MAX", 300)
# Knowledge-article attachments: per-file limit, files per save, and attached (not removed) files per article.
KB_ATTACHMENT_MAX_BYTES = env_int("KB_ATTACHMENT_MAX_MB", 25) * 1024 * 1024
KB_ATTACHMENT_MAX_FILES = env_int("KB_ATTACHMENT_MAX_FILES", 10)
KB_ATTACHMENT_MAX_PER_ARTICLE = env_int("KB_ATTACHMENT_MAX_PER_ARTICLE", 20)
# Attachment preview of Word/Excel/PowerPoint: LibreOffice converts them to PDF when available ("auto" = find it,
# "off", or the full path to soffice/soffice.exe); otherwise a built-in simplified preview is used.
PREVIEW_LIBREOFFICE = os.environ.get("PREVIEW_LIBREOFFICE", "auto").strip() or "auto"
PREVIEW_CONVERT_TIMEOUT = env_int("PREVIEW_CONVERT_TIMEOUT", 90)
# At most this many LibreOffice conversions run at the same time per server process; a preview that cannot start
# within PREVIEW_QUEUE_WAIT seconds shows the built-in simplified preview instead (audit PERF-006, Dec 2026).
PREVIEW_MAX_CONVERSIONS = max(1, env_int("PREVIEW_MAX_CONVERSIONS", 2))
PREVIEW_QUEUE_WAIT = max(0, env_int("PREVIEW_QUEUE_WAIT", 15))
# Limits against crafted or huge Office files for both previews (audit SEC-009, Dec 2026): largest XML part
# (5 MB = about 1,000 pages of Word text), largest unpacked .docx/.xlsx/.pptx, and how many built-in previews (they run
# inside the server process) may run at the same time. Larger files can always be downloaded.
PREVIEW_MAX_PART_MB = max(1, env_int("PREVIEW_MAX_PART_MB", 5))
PREVIEW_MAX_UNZIPPED_MB = max(1, env_int("PREVIEW_MAX_UNZIPPED_MB", 100))
PREVIEW_MAX_BUILTIN = max(1, env_int("PREVIEW_MAX_BUILTIN", 2))
# pdf.js ships ES modules (.mjs) and WebAssembly: make sure every Python/OS serves them with the right type.
mimetypes.add_type("text/javascript", ".mjs")
mimetypes.add_type("application/wasm", ".wasm")
# Old Office formats (.doc/.xls/.ppt) can carry macros; production may switch them off.
UPLOAD_ALLOW_LEGACY_OFFICE = env_bool("UPLOAD_ALLOW_LEGACY_OFFICE", True)
# Optional virus scan: a command run for every upload; "{path}" is replaced by a temporary copy of the file.
# Exit code 0 = clean, anything else = rejected. Example (Microsoft Defender):
#   "C:\Program Files\Windows Defender\MpCmdRun.exe" -Scan -ScanType 3 -File "{path}" -DisableRemediation
UPLOAD_SCAN_COMMAND = os.environ.get("UPLOAD_SCAN_COMMAND", "").strip()
UPLOAD_SCAN_TIMEOUT = env_int("UPLOAD_SCAN_TIMEOUT", 60)

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --- Authentication
LOGIN_URL = "accounts:login"
LOGIN_REDIRECT_URL = "dashboard:home"
LOGOUT_REDIRECT_URL = "accounts:login"

# --- Security / sessions
SECURE_COOKIES = env_bool("DJANGO_SECURE_COOKIES", not DEBUG)
SESSION_COOKIE_SECURE = SECURE_COOKIES
CSRF_COOKIE_SECURE = SECURE_COOKIES
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = 60 * 60 * 8  # 8 hours (absolute)
SESSION_EXPIRE_AT_BROWSER_CLOSE = True
# Sign out after this many minutes without any request (0 = off). Production template: 60.
SESSION_IDLE_TIMEOUT_MINUTES = env_int("SESSION_IDLE_TIMEOUT_MINUTES", 0)
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"
X_FRAME_OPTIONS = "DENY"
# Content-Security-Policy (apps/common/middleware.py): "enforce" (default), "report-only" (browser only reports what
# it would block, in its console) or "off".
CSP_MODE = (os.environ.get("CSP_MODE") or "enforce").strip().lower()
if CSP_MODE not in {"enforce", "report-only", "off"}:
    raise ImproperlyConfigured("CSP_MODE must be 'enforce', 'report-only' or 'off'.")

# HTTPS (switch on only when the site is really served over HTTPS - see docs/DEPLOYMENT.md)
SECURE_SSL_REDIRECT = env_bool("DJANGO_SECURE_SSL_REDIRECT", False)
# HSTS (VAPT F-03). Left off by default (0) on purpose: turn it on a week or two after go-live, once HTTPS
# is stable for everyone, by setting DJANGO_HSTS_SECONDS=31536000. When it is on, includeSubDomains and
# preload default to on too, so the administrator flips a single switch; either can still be overridden.
SECURE_HSTS_SECONDS = env_int("DJANGO_HSTS_SECONDS", 0)
_hsts_on = SECURE_HSTS_SECONDS > 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = env_bool("DJANGO_HSTS_INCLUDE_SUBDOMAINS", _hsts_on)
SECURE_HSTS_PRELOAD = env_bool("DJANGO_HSTS_PRELOAD", _hsts_on)
# Behind IIS/nginx that terminates HTTPS and sets X-Forwarded-Proto
if env_bool("DJANGO_BEHIND_HTTPS_PROXY", False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS")

# Sign-in lockout (counts LoginHistory "failed sign-in" rows)
LOGIN_FAILURE_LIMIT = env_int("LOGIN_FAILURE_LIMIT", 5)            # per username
LOGIN_IP_FAILURE_LIMIT = env_int("LOGIN_IP_FAILURE_LIMIT", 20)     # per client address
LOGIN_LOCKOUT_MINUTES = env_int("LOGIN_LOCKOUT_MINUTES", 15)

# Django admin site: URL prefix and whether only superusers may use it
ADMIN_URL = os.environ.get("DJANGO_ADMIN_URL", "admin/").strip().strip("/") + "/"
if not re.fullmatch(r"[A-Za-z0-9._~-]+(/[A-Za-z0-9._~-]+)*/", ADMIN_URL):
    raise ImproperlyConfigured(
        "DJANGO_ADMIN_URL must be a plain path such as 'manage-site/' (letters, digits, '-', '_', '.'); "
        f"got {ADMIN_URL!r}. Replace any <...> placeholder in .env."
    )
ADMIN_SUPERUSER_ONLY = env_bool("DJANGO_ADMIN_SUPERUSER_ONLY", False)

# --- Email (console backend by default: messages are printed in the server window instead of being sent)
EMAIL_BACKEND = os.environ.get("DJANGO_EMAIL_BACKEND", "django.core.mail.backends.console.EmailBackend")
EMAIL_HOST = os.environ.get("EMAIL_HOST", "localhost")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "25") or 25)
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
EMAIL_USE_TLS = env_bool("EMAIL_USE_TLS", False)
EMAIL_USE_SSL = env_bool("EMAIL_USE_SSL", False)
EMAIL_TIMEOUT = 10  # seconds; a slow mail server must not hang requests
# "immediate": send right after the change is saved (inside the request); "queue": only store the email,
# `send_pending_notifications` (scheduled) sends it - users never wait for the mail server.
NOTIFICATION_EMAIL_MODE = os.environ.get("NOTIFICATION_EMAIL_MODE", "immediate").strip().lower()
# Immediate mode: send from a background thread right after saving, so nobody waits for the mail server (audit
# ARCH-002, Dec 2026). False = send inside the request as before (default while running the tests).
NOTIFICATION_EMAIL_BACKGROUND = env_bool("NOTIFICATION_EMAIL_BACKGROUND", "test" not in sys.argv)
if NOTIFICATION_EMAIL_MODE not in {"immediate", "queue"}:
    raise ImproperlyConfigured("NOTIFICATION_EMAIL_MODE must be 'immediate' or 'queue'.")
ADMINS = [("Administrator", a) for a in env_list("DJANGO_ADMIN_EMAILS")]
SERVER_EMAIL = os.environ.get("SERVER_EMAIL", "") or os.environ.get("DEFAULT_FROM_EMAIL", "noreply@localhost")
# --- Branding (shown in the browser title, sidebar, sign-in page, emails and report exports)
APP_NAME = os.environ.get("APP_NAME", "Titas Gas Ticketing System")
APP_SHORT_NAME = os.environ.get("APP_SHORT_NAME", "Titas Gas")
APP_TAGLINE = os.environ.get("APP_TAGLINE", "Ticketing System")
ORG_NAME = os.environ.get("ORG_NAME", "Titas Gas Transmission and Distribution PLC")
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", f"{APP_NAME} <noreply@localhost>")

# --- Notifications
# Public address of this application, used for links inside notification emails.
SITE_URL = os.environ.get("SITE_URL", "http://127.0.0.1:8000").rstrip("/")
NOTIFICATION_SUBJECT_PREFIX = os.environ.get("NOTIFICATION_SUBJECT_PREFIX", "[Titas Gas Ticketing] ").rstrip() + " "
NOTIFICATION_EMAIL_MAX_ATTEMPTS = 5
# "New ticket" goes only to the ticket assigners of the category's handling departments (set on the category form);
# False = every assigner, as before (the rollback switch of docs/NEW_TICKET_NOTIFICATION_RECIPIENTS.md).
NEW_TICKET_ALERTS_BY_DEPARTMENT = env_bool("NEW_TICKET_ALERTS_BY_DEPARTMENT", True)
# E-mails sent over one mail-server connection before it is closed and a new one opened (load test 15 Dec 2026: one
# connection per e-mail before). 1 = the previous behaviour.
NOTIFICATION_EMAIL_BATCH_SIZE = max(1, env_int("NOTIFICATION_EMAIL_BATCH_SIZE", 100))

# --- SLA
SLA_AT_RISK_PERCENT = 75  # a running SLA is "at risk" once this % of its target time has been used
# Dashboard / SLA-overview figures are cached this many seconds (0 = always recompute; tests use 0).
SLA_FIGURES_CACHE_SECONDS = env_int("SLA_FIGURES_CACHE_SECONDS", 0 if "test" in sys.argv else 60)
# In-process cache (one server process with several threads). Use Redis/Memcached only if several processes run.
CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "tv-default"}}

# --- Audit log
# Only enable behind a trusted reverse proxy that sets X-Forwarded-For; otherwise clients can spoof their IP.
AUDIT_TRUST_X_FORWARDED_FOR = env_bool("AUDIT_TRUST_X_FORWARDED_FOR", False)

# --- Operations (Phase 10)
BACKUP_DIR = Path(os.environ.get("BACKUP_DIR", "") or BASE_DIR / "backups")
BACKUP_KEEP = env_int("BACKUP_KEEP", 14)  # number of backups to keep (older ones are deleted)
# Optional at-rest encryption of backup files (VAPT F-06). Empty = off (plain files, unchanged behaviour).
# Set BACKUP_ENCRYPTION_KEY in .env to a secret passphrase to encrypt the database dump and media.zip with
# AES-256-GCM; the manifest stays readable and the checksums still cover the real (decrypted) data. Keep this
# passphrase safe and separate from the backups - without it an encrypted backup cannot be restored.
BACKUP_ENCRYPTION_KEY = os.environ.get("BACKUP_ENCRYPTION_KEY", "").strip()
# PostgreSQL backups (Phase 4): folder of pg_dump/pg_restore (empty = PATH or C:\Program Files\PostgreSQL\<n>\bin)
# and the longest a dump may take.
PG_BIN_DIR = os.environ.get("PG_BIN_DIR", "").strip()
PG_BACKUP_TIMEOUT = max(60, env_int("PG_BACKUP_TIMEOUT", 3600))
# A scheduled job is reported as "not running" when its last successful run is older than this many minutes.
JOB_STALE_MINUTES = {"check_sla": 15, "send_pending_notifications": 30, "purge_notifications": 60 * 26, "backup": 60 * 26}

# Requests slower than this many milliseconds are logged as a warning (path and timing only). 0 = off.
SLOW_REQUEST_MS = max(0, env_int("SLOW_REQUEST_MS", 0))

# --- Logging: rotating files in LOG_DIR plus the console. Server errors (HTTP 500) land in error.log.
LOG_DIR = Path(os.environ.get("LOG_DIR", "") or BASE_DIR / "logs")
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
LOG_TO_FILES = env_bool("LOG_TO_FILES", "test" not in sys.argv)
if LOG_TO_FILES:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
# Several processes (server processes, the job runner) must not share one log file: on Windows the file cannot be
# rotated while another process has it open (Phase 4, Dec 2026). LOG_FILE_TAG gives a process its own files
# (app-<tag>.log, error-<tag>.log). Unless it is set, the job runner uses "jobs" and `serve --port N` (an extra server
# process) uses N; `serve` without --port keeps app.log / error.log as before.


def _default_log_tag(argv):
    command = argv[1] if len(argv) > 1 else ""
    if command == "run_jobs":
        return "jobs"
    if command == "serve":
        for i, arg in enumerate(argv):
            if arg.startswith("--port="):
                return arg.split("=", 1)[1]
            if arg == "--port" and i + 1 < len(argv):
                return argv[i + 1]
    return ""


LOG_FILE_TAG = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("LOG_FILE_TAG", "") or _default_log_tag(sys.argv))
_log_suffix = f"-{LOG_FILE_TAG}" if LOG_FILE_TAG else ""
LOG_FILE_NAMES = (f"app{_log_suffix}.log", f"error{_log_suffix}.log")
_handlers = {
    # During `manage.py test` the console stays quiet (tests provoke errors on purpose).
    "console": {"class": "logging.StreamHandler", "formatter": "plain",
                "level": "CRITICAL" if "test" in sys.argv else "DEBUG"},
}
if LOG_TO_FILES:
    _handlers.update({
        "app_file": {"class": "apps.common.log_handlers.ProcessSafeRotatingFileHandler",
                     "filename": str(LOG_DIR / LOG_FILE_NAMES[0]),
                     "maxBytes": 5 * 1024 * 1024, "backupCount": 10, "encoding": "utf-8", "formatter": "plain"},
        "error_file": {"class": "apps.common.log_handlers.ProcessSafeRotatingFileHandler",
                       "filename": str(LOG_DIR / LOG_FILE_NAMES[1]),
                       "maxBytes": 5 * 1024 * 1024, "backupCount": 10, "encoding": "utf-8", "formatter": "plain",
                       "level": "ERROR"},
    })
_targets = ["console"] + (["app_file", "error_file"] if LOG_TO_FILES else [])
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"plain": {"format": "{asctime} {levelname} {name} {message}", "style": "{"}},
    "filters": {"require_debug_false": {"()": "django.utils.log.RequireDebugFalse"}},
    "handlers": {**_handlers, "mail_admins": {"class": "django.utils.log.AdminEmailHandler", "level": "ERROR",
                                              "filters": ["require_debug_false"]}},
    "root": {"handlers": _targets, "level": LOG_LEVEL},
    "loggers": {
        "django": {"handlers": _targets, "level": "INFO", "propagate": False},
        "django.request": {"handlers": _targets + ["mail_admins"], "level": "ERROR", "propagate": False},
        "django.security": {"handlers": _targets, "level": "WARNING", "propagate": False},
        "django.server": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}

# --- Tests only: fast password hashing (never used when running the server)
if "test" in sys.argv:
    PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
