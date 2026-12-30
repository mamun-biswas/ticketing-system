from django.core.management.base import BaseCommand, CommandError

from apps.operations import services


class Command(BaseCommand):
    help = ("Restore the database (and uploaded files) from a backup folder. STOP THE APPLICATION SERVER FIRST. "
            "A safety copy of the current state is made before anything is replaced.")

    def add_arguments(self, parser):
        parser.add_argument("folder", nargs="?", help="Backup folder (name inside BACKUP_DIR or a full path). "
                                                      "Leave empty to list the available backups.")
        parser.add_argument("--no-media", action="store_true", help="Restore the database only.")
        parser.add_argument("--yes", action="store_true", help="Do not ask for confirmation.")

    def handle(self, *args, **options):
        if not options["folder"]:
            rows = services.list_backups()
            if not rows:
                self.stdout.write("No backups found.")
            for b in rows:
                self.stdout.write(f"{b['name']:32} {b['kind']:12} {services._human_size(b['size'])}")
            return
        from pathlib import Path

        from django.conf import settings

        folder = Path(options["folder"])
        if not folder.is_absolute():
            folder = Path(settings.BACKUP_DIR) / folder
        try:
            manifest = services.verify_backup(folder)
        except services.OperationError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(f"Backup {folder.name} from {manifest.get('created_at')} - checksums OK.")
        for label, n in manifest.get("row_counts", {}).items():
            self.stdout.write(f"  {label}: {n}")
        if "db.sqlite3" not in manifest.get("files", {}):  # PostgreSQL backup (Phase 4): checked, nothing changed
            self.stdout.write("This is a PostgreSQL backup (db.dump). Nothing was changed: restore it with pg_restore "
                              "as described in docs/BACKUP_RESTORE.md.")
            return
        if not options["yes"]:
            answer = input("This REPLACES the current database" + ("" if options["no_media"] else " and uploaded files")
                           + ". Type RESTORE to continue: ")
            if answer.strip() != "RESTORE":
                raise CommandError("Cancelled.")
        try:
            safety = services.restore_backup(folder, include_media=not options["no_media"])
        except services.OperationError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(self.style.SUCCESS(f"Restored. The previous state was saved in {safety}."))
        self.stdout.write("Next: run `python manage.py migrate` (needed if the backup is from an older version), "
                          "then start the server.")
