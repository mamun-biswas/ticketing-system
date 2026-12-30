from django.core.management.base import BaseCommand, CommandError

from apps.operations import services


class Command(BaseCommand):
    help = ("Back up the database (SQLite: copy of the file; PostgreSQL: pg_dump) and uploaded files into a dated "
            "folder in BACKUP_DIR (safe while the server runs). Old backups beyond BACKUP_KEEP are deleted. "
            "Schedule it daily.")

    def add_arguments(self, parser):
        parser.add_argument("--no-media", action="store_true", help="Skip the uploaded files (database only).")
        parser.add_argument("--keep", type=int, default=None, help="How many backups to keep (default: BACKUP_KEEP).")

    def handle(self, *args, **options):
        try:
            with services.record_job("backup") as run:
                folder = services.create_backup(include_media=not options["no_media"], keep=options["keep"])
                run.message = f"Created {folder.name}"
        except services.OperationError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS(f"Backup created: {folder}"))
