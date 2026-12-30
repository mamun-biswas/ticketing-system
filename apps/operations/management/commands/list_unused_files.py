"""List uploaded files that no record points to (audit DATA-002, Dec 2026). Read-only: nothing is deleted.

Such files stayed behind when a save failed before 25 Dec 2026, or when the server stopped in the middle of an upload.
Only files older than --minutes are listed, so an upload that is being saved right now does not appear.
"""
import os
import time
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand

from apps.knowledge_base.models import KBAttachment
from apps.operations.services import _human_size
from apps.tickets.models import TicketAttachment
from apps.vendors.models import VendorDocument

FOLDERS = {"ticket_attachments": TicketAttachment, "kb_attachments": KBAttachment, "vendor_documents": VendorDocument}


def unused_files(minutes=60):
    """[(path below the media folder, bytes)] of files older than `minutes` without a record."""
    root, newest, found = Path(settings.MEDIA_ROOT), time.time() - minutes * 60, []
    for folder, model in FOLDERS.items():
        stored = [path for path in sorted((root / folder).rglob("*")) if path.is_file()]  # before the records are read
        known = set(model.objects.values_list("file", flat=True).iterator())
        for path in stored:
            name = path.relative_to(root).as_posix()
            try:
                info = os.stat(path)
            except OSError:
                continue  # gone meanwhile
            if name not in known and info.st_mtime < newest:
                found.append((name, info.st_size))
    return found


class Command(BaseCommand):
    help = "List uploaded files that no ticket, article or vendor document points to. Nothing is deleted."

    def add_arguments(self, parser):
        parser.add_argument("--minutes", type=int, default=60, help="Skip files younger than this (default 60).")

    def handle(self, *args, **options):
        found = unused_files(max(0, options["minutes"]))
        for name, size in found:
            self.stdout.write(f"{name}  {_human_size(size)}")
        self.stdout.write(f"{len(found)} file(s) without a record, {_human_size(sum(size for _, size in found))}. "
                          "Nothing was deleted." if found else "Every uploaded file has a record.")
