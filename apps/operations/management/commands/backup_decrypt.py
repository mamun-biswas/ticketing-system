from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.operations import crypto, services


class Command(BaseCommand):
    help = ("Decrypt the files of an encrypted backup folder so they can be used directly (for example to run "
            "pg_restore on a PostgreSQL db.dump). Writes the decrypted files next to the .enc files. Needs "
            "BACKUP_ENCRYPTION_KEY to be set to the passphrase the backup was made with.")

    def add_arguments(self, parser):
        parser.add_argument("folder", help="Path to the backup folder (the one that holds manifest.json).")
        parser.add_argument("--out", default=None, help="Where to write the decrypted files (default: the same folder).")

    def handle(self, *args, **options):
        folder = Path(options["folder"])
        out = Path(options["out"]) if options["out"] else folder
        if not getattr(settings, "BACKUP_ENCRYPTION_KEY", ""):
            raise CommandError("BACKUP_ENCRYPTION_KEY is not set; cannot decrypt.")
        try:
            manifest = services.verify_backup(folder)
        except services.OperationError as exc:
            raise CommandError(str(exc)) from exc
        if not manifest.get("encrypted"):
            self.stdout.write("This backup is not encrypted; nothing to do.")
            return
        out.mkdir(parents=True, exist_ok=True)
        for name in manifest.get("files", {}):
            enc = folder / (name + crypto.ENC_SUFFIX)
            try:
                crypto.decrypt_file(enc, out / name, settings.BACKUP_ENCRYPTION_KEY)
            except crypto.BackupCryptoError as exc:
                raise CommandError(str(exc)) from exc
            self.stdout.write(self.style.SUCCESS(f"Decrypted {name}"))
        self.stdout.write(self.style.SUCCESS(f"Decrypted files written to: {out}"))
