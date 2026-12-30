"""Store uploaded files together with their records (audit DATA-002, Dec 2026).

The database undoes a failed save, the file system does not: when anything failed after an upload had been written, the
record was rolled back but the file stayed in the media folder with nothing pointing to it. Use both parts together:

    with atomic_with_files():           # or @atomic_with_files() on a service
        attachment = TicketAttachment(..., file=upload)
        store_file(attachment)          # writes the file and notes it
        attachment.save()

When the block ends with an error, the files written inside it are deleted after the rollback. Files are only deleted
when the error happened inside the block: if the commit itself fails, it is not certain that the record is missing, so
the file is kept (`manage.py list_unused_files` shows such files). Blocks can be nested, like `transaction.atomic()`:
an inner block deletes only its own files, and when the outer one fails later, all of them go.
"""
import logging
import threading
from contextlib import contextmanager

from django.db import transaction

logger = logging.getLogger(__name__)
_state = threading.local()  # .files: [(storage, name), ...] written in the current outermost block


@contextmanager
def atomic_with_files():
    outermost = getattr(_state, "files", None) is None
    if outermost:
        _state.files = []
    files = _state.files
    start, finished = len(files), False
    try:
        with transaction.atomic():
            yield
            finished = True
    except BaseException:
        if not finished:
            written = files[start:]
            del files[start:]
            for storage, name in written:
                _delete(storage, name)
        raise
    finally:
        if outermost:
            _state.files = None


def store_file(instance, field="file"):
    """Write the new upload of an unsaved record to the storage (Django would do the same in `save()`) and note it."""
    upload = getattr(instance, field)
    upload.save(upload.name, upload.file, save=False)
    files = getattr(_state, "files", None)
    if files is not None:
        files.append((upload.storage, upload.name))


def _delete(storage, name):
    try:
        storage.delete(name)
    except OSError as exc:  # e.g. held open by a virus scanner; never hides the original error
        logger.warning("The file %s of a failed save could not be deleted: %s", name, exc)
