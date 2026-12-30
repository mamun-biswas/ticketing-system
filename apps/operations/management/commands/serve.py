"""Run the application with Waitress, a production-grade WSGI server that works on Windows (Phase 10)."""
import os
import sys

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
# Largest request body Waitress accepts, in MB. Same as the documented IIS/nginx limit (256 MB = 10 files of 25 MB plus
# the form): without it Waitress's own default (1 GiB) applies when it is reached directly (audit SEC-007, Dec 2026).
DEFAULT_MAX_BODY_MB = 256
# Open connections Waitress accepts at the same time (Waitress's own default) and how long an idle browser connection
# is kept, in seconds. Every browser keeps its connection open between clicks, so without IIS/nginx in front the limit
# is reached at about 100 simultaneous users (load test 15 Dec 2026). Raising it does not add speed: one process still
# uses one CPU core.
DEFAULT_CONNECTION_LIMIT = 100
DEFAULT_CHANNEL_TIMEOUT = 120


def max_connection_limit():
    """Highest connection limit Waitress can really handle here. Waitress watches its sockets with select(), which
    handles at most 512 sockets on Windows and 1,024 file descriptors elsewhere (the load test stopped the server with
    "filedescriptor out of range in select()" at about 1,000 connections). Some descriptors are needed for the
    listening socket, Waitress's internal trigger, the database and log files, so the usable maximum is lower."""
    return 450 if sys.platform.startswith("win") else 900


def env_int(name, default):
    return int(os.environ.get(name, "") or default)


def largest_submission_bytes():
    """The biggest upload the application itself allows in one request (files per submission x size per file)."""
    return max(settings.TICKET_ATTACHMENT_MAX_FILES * settings.TICKET_ATTACHMENT_MAX_BYTES,
               settings.KB_ATTACHMENT_MAX_FILES * settings.KB_ATTACHMENT_MAX_BYTES,
               settings.VENDOR_DOCUMENT_MAX_BYTES)


class Command(BaseCommand):
    help = ("Serve the application with Waitress (use this instead of runserver for real use). "
            "Run `python manage.py collectstatic` first; run_production.bat does both.")

    def add_arguments(self, parser):
        parser.add_argument("--host", default=os.environ.get("SERVER_HOST", "127.0.0.1"),
                            help="Address to listen on (0.0.0.0 = all network interfaces). Default: SERVER_HOST or 127.0.0.1.")
        parser.add_argument("--port", type=int, default=int(os.environ.get("SERVER_PORT", "8000") or 8000))
        parser.add_argument("--threads", type=int, default=int(os.environ.get("SERVER_THREADS", "8") or 8))
        parser.add_argument("--max-body-mb", type=int,
                            default=int(os.environ.get("SERVER_MAX_REQUEST_BODY_MB", "") or DEFAULT_MAX_BODY_MB),
                            help="Largest request body accepted, in MB; bigger requests get error 413. "
                                 f"Default: SERVER_MAX_REQUEST_BODY_MB or {DEFAULT_MAX_BODY_MB}.")
        parser.add_argument("--connection-limit", type=int,
                            default=env_int("SERVER_CONNECTION_LIMIT", DEFAULT_CONNECTION_LIMIT),
                            help="Open connections accepted at the same time; more wait or are refused. "
                                 f"Default: SERVER_CONNECTION_LIMIT or {DEFAULT_CONNECTION_LIMIT}. Behind IIS/nginx the "
                                 "default is enough; without a proxy every open browser uses one.")
        parser.add_argument("--channel-timeout", type=int,
                            default=env_int("SERVER_CHANNEL_TIMEOUT", DEFAULT_CHANNEL_TIMEOUT),
                            help="Seconds an idle connection is kept open. "
                                 f"Default: SERVER_CHANNEL_TIMEOUT or {DEFAULT_CHANNEL_TIMEOUT}.")
        parser.add_argument("--allow-debug", action="store_true",
                            help="Allow DEBUG=True (only on 127.0.0.1; never for other computers).")

    def handle(self, *args, **options):
        host = options["host"]
        if settings.DEBUG:
            if host not in LOCAL_HOSTS:
                raise CommandError("Refusing to serve other computers while DEBUG=True: error pages would reveal "
                                   "internal details. Set DJANGO_DEBUG=False in .env.")
            if not options["allow_debug"]:
                raise CommandError("DEBUG=True is for development (run.bat). Set DJANGO_DEBUG=False in .env, "
                                   "or add --allow-debug to test locally.")
        if not settings.DEBUG and not (settings.STATIC_ROOT and os.path.isdir(settings.STATIC_ROOT)):
            raise CommandError("Static files are not collected. Run `python manage.py collectstatic --noinput` first.")
        if host not in LOCAL_HOSTS and set(settings.ALLOWED_HOSTS) <= LOCAL_HOSTS:
            self.stderr.write(self.style.WARNING(
                "DJANGO_ALLOWED_HOSTS only lists this computer; add the server's name or address so others can connect."))
        call_command("check", deploy=True, fail_level="ERROR")
        try:
            from waitress import serve
        except ImportError as exc:  # pragma: no cover - requirements.txt installs it
            raise CommandError("Waitress is not installed: python -m pip install -r requirements.txt") from exc
        from config.wsgi import application

        if options["max_body_mb"] < 1:
            raise CommandError("--max-body-mb / SERVER_MAX_REQUEST_BODY_MB must be at least 1.")
        max_body = options["max_body_mb"] * 1024 * 1024
        if max_body < largest_submission_bytes():
            self.stderr.write(self.style.WARNING(
                f"SERVER_MAX_REQUEST_BODY_MB ({options['max_body_mb']}) is smaller than the largest upload the application "
                f"allows ({largest_submission_bytes() // (1024 * 1024)} MB in one submission); such uploads will fail."))
        limit, timeout = options["connection_limit"], options["channel_timeout"]
        if not 1 <= limit <= max_connection_limit():
            raise CommandError(
                f"--connection-limit / SERVER_CONNECTION_LIMIT must be between 1 and {max_connection_limit()} on this "
                "operating system (Waitress uses select()). For more simultaneous users put IIS or nginx in front "
                "(docs/DEPLOYMENT.md) instead of raising the limit.")
        if timeout < 1:
            raise CommandError("--channel-timeout / SERVER_CHANNEL_TIMEOUT must be at least 1 second.")
        kwargs = {"host": host, "port": options["port"], "threads": options["threads"], "ident": settings.APP_SHORT_NAME,
                  "max_request_body_size": max_body, "connection_limit": limit, "channel_timeout": timeout}
        proxy = os.environ.get("WAITRESS_TRUSTED_PROXY", "").strip()
        if not proxy and host not in LOCAL_HOSTS:
            self.stderr.write(self.style.WARNING(
                "Serving other computers without IIS/nginx in front (set-up A). Every open browser holds one of the "
                f"{limit} connections, so at about that many simultaneous users new people cannot connect. For "
                "production use set-up B (docs/DEPLOYMENT.md)."))
        if proxy:  # IIS/nginx in front: trust its forwarded headers
            kwargs.update(trusted_proxy=proxy, trusted_proxy_headers={"x-forwarded-proto", "x-forwarded-for"},
                          clear_untrusted_proxy_headers=True)
        self.stdout.write(f"Serving {settings.APP_NAME} on http://{host}:{options['port']}/ with {options['threads']} threads "
                          f"(up to {limit} connections, idle ones closed after {timeout} s; request bodies up to "
                          f"{options['max_body_mb']} MB; Ctrl+C to stop).")
        serve(application, **kwargs)  # blocks until stopped
