"""Run the application with Waitress, a production-grade WSGI server that works on Windows (Phase 10)."""
import os

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


class Command(BaseCommand):
    help = ("Serve the application with Waitress (use this instead of runserver for real use). "
            "Run `python manage.py collectstatic` first; run_production.bat does both.")

    def add_arguments(self, parser):
        parser.add_argument("--host", default=os.environ.get("SERVER_HOST", "127.0.0.1"),
                            help="Address to listen on (0.0.0.0 = all network interfaces). Default: SERVER_HOST or 127.0.0.1.")
        parser.add_argument("--port", type=int, default=int(os.environ.get("SERVER_PORT", "8000") or 8000))
        parser.add_argument("--threads", type=int, default=int(os.environ.get("SERVER_THREADS", "8") or 8))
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

        kwargs = {"host": host, "port": options["port"], "threads": options["threads"], "ident": settings.APP_SHORT_NAME}
        proxy = os.environ.get("WAITRESS_TRUSTED_PROXY", "").strip()
        if proxy:  # IIS/nginx in front: trust its forwarded headers
            kwargs.update(trusted_proxy=proxy, trusted_proxy_headers={"x-forwarded-proto", "x-forwarded-for"},
                          clear_untrusted_proxy_headers=True)
        self.stdout.write(f"Serving {settings.APP_NAME} on http://{host}:{options['port']}/ with {options['threads']} threads "
                          "(Ctrl+C to stop).")
        serve(application, **kwargs)  # blocks until stopped
