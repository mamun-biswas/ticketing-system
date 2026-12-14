"""Background sending of notification emails in "immediate" mode (technical audit ARCH-002, Dec 2026).

Before: right after a change was saved, the same web request connected to the mail server and sent every email one
after another (up to EMAIL_TIMEOUT = 10 s each when the mail server is slow or unreachable), so the person saving
waited and one of the server's threads was busy.

Now: the request hands the notification ids to one sender thread per process and returns at once. The thread sends
them in order with `services.send_emails` (which records sent/failed on each notification) and closes its database
connection after each batch. Emails still waiting when the process stops stay *pending* in the database and are sent
by the scheduled `send_pending_notifications` job (every 10 minutes); at a normal exit the thread is given up to
`DRAIN_SECONDS` to finish. `NOTIFICATION_EMAIL_BACKGROUND=False` sends inside the request as before (the default
under `manage.py test`). "queue" mode is unchanged and still recommended for production.
"""
import atexit
import logging
import queue
import threading

from django.db import connection

logger = logging.getLogger(__name__)
DRAIN_SECONDS = 30


class BackgroundSender:
    def __init__(self, send):
        self._send = send  # callable(list_of_notification_ids)
        self._queue = queue.Queue()
        self._lock = threading.Lock()
        self._thread = None

    def submit(self, pks):
        self._queue.put(list(pks))
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._run, name="notification-email-sender", daemon=True)
                self._thread.start()

    def _run(self):
        while True:
            pks = self._queue.get()
            try:
                self._send(pks)
            except Exception:  # noqa: BLE001 - one failed batch must not stop later emails; they stay pending
                logger.exception("Background sending of notification emails %s failed", pks)
            finally:
                connection.close()  # do not keep a database connection open between batches
                self._queue.task_done()

    def wait(self, timeout=None):
        """Block until every submitted batch has been handled (tests, process exit). True if all were handled."""
        done = threading.Event()

        def join():
            self._queue.join()
            done.set()
        threading.Thread(target=join, daemon=True).start()
        return done.wait(timeout)


def _send(pks):
    from apps.notifications.services import send_emails

    send_emails(pks)


sender = BackgroundSender(_send)
atexit.register(sender.wait, DRAIN_SECONDS)
