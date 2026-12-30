"""Create notifications and deliver their emails.

Public API for every module:  notify(recipients=[...], event_type=..., title=..., message=..., link=..., target=obj, actor=user)
In-app notifications are written inside the caller's transaction; emails are sent after it commits and can
never break the caller (failures are stored on the notification and retried by `send_pending_notifications`).
"""
import logging
import re
import smtplib
import socket
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.mail import get_connection, send_mail
from django.db import connection, transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone

from .models import EmailStatus, EventType, Notification, NotificationPreference

logger = logging.getLogger(__name__)

# event type -> NotificationPreference field that controls its email
EVENT_PREFERENCE = {
    EventType.TICKET_CREATED: "email_new_tickets",
    EventType.TICKET_ASSIGNED: "email_assigned",
    EventType.TICKET_UNASSIGNED: "email_assigned",
    EventType.TICKET_STATUS: "email_status",
    EventType.TICKET_REOPENED: "email_status",
    EventType.TICKET_COMMENT: "email_comments",
    EventType.TICKET_APPROVAL: "email_new_tickets",
    EventType.TICKET_APPROVED: "email_status",
    EventType.TICKET_REJECTED: "email_status",
    EventType.SLA_WARNING: "email_sla",
    EventType.SLA_BREACH: "email_sla",
    EventType.INCIDENT_DECLARED: "email_incidents",
    EventType.INCIDENT_ASSIGNED: "email_incidents",
    EventType.INCIDENT_STATUS: "email_incidents",
    EventType.INCIDENT_UPDATE: "email_incidents",
    EventType.KB_REVIEW: "email_knowledge",
    EventType.KB_PUBLISHED: "email_knowledge",
    EventType.KB_RETURNED: "email_knowledge",
}


def users_with_permission(app_label, codename):
    """Active internal users (not vendor users) who hold a permission through a role or directly."""
    perm = Permission.objects.get(content_type__app_label=app_label, codename=codename)
    return get_user_model().objects.filter(is_active=True, vendor__isnull=True).filter(
        Q(groups__permissions=perm) | Q(user_permissions=perm)).distinct()


def get_preference(user):
    """The user's saved preference, or an unsaved one with all defaults (everything on)."""
    try:
        return user.notification_preference
    except NotificationPreference.DoesNotExist:
        return NotificationPreference(user=user)


def preferences_for(users):
    """Saved preferences of `users` by user id: one query per 900 people instead of one per person (audit PERF-007).
    People without a saved preference are absent (defaults apply)."""
    ids = [user.pk for user in users]
    found = {}
    for start in range(0, len(ids), 900):  # below the smallest SQLite parameter limit
        found.update((p.user_id, p) for p in NotificationPreference.objects.filter(user_id__in=ids[start:start + 900]))
    return found


def wants_email(user, event_type, preference=None):
    """`preference`: the user's preference if already read (e.g. from `preferences_for`), else it is looked up."""
    if not user.email:
        return False
    pref = preference if preference is not None else get_preference(user)
    if not pref.email_enabled:
        return False
    field = EVENT_PREFERENCE.get(event_type)
    return True if field is None else bool(getattr(pref, field))


def safe_link(link):
    """Only relative links inside this application are accepted."""
    return link if link.startswith("/") and not link.startswith("//") and "\\" not in link else ""


def notify(*, recipients, event_type, title, message="", link="", target=None, actor=None):
    """Create one notification per distinct active recipient (never for the actor). Returns the notifications."""
    content_type = ContentType.objects.get_for_model(target, for_concrete_model=False) if target is not None else None
    people, seen = [], set()
    for user in recipients:
        if user is None or user.pk in seen or not user.is_active or (actor is not None and user.pk == actor.pk):
            continue
        seen.add(user.pk)
        people.append(user)
    saved = preferences_for([user for user in people if user.email])  # one query, not one per person (PERF-007)
    rows = []
    for user in people:
        pref = saved.get(user.pk) or NotificationPreference(user=user)
        rows.append(Notification(
            recipient=user, event_type=event_type, title=title[:200], message=message[:500], link=safe_link(link),
            content_type=content_type, object_id=str(target.pk) if target is not None else "", actor=actor,
            email_status=EmailStatus.PENDING if wants_email(user, event_type, pref) else EmailStatus.SKIPPED))
    if rows and connection.features.can_return_rows_from_bulk_insert:
        created = Notification.objects.bulk_create(rows)  # one INSERT, ids returned (SQLite 3.35+, PostgreSQL)
    else:
        for row in rows:
            row.save()
        created = rows
    pending = [n.pk for n in created if n.email_status == EmailStatus.PENDING]
    if pending and getattr(settings, "NOTIFICATION_EMAIL_MODE", "immediate") == "immediate":
        transaction.on_commit(lambda: deliver_now(pending))
    # "queue" mode: the emails stay pending; `send_pending_notifications` (scheduled) sends them.
    return created


# ------------------------------------------------------------------ email delivery
def _subject(notification):
    return settings.NOTIFICATION_SUBJECT_PREFIX + re.sub(r"\s+", " ", notification.title).strip()


def send_email(notification, connection=None):
    """Send one notification email. Never raises: the outcome is stored on the notification.

    `connection`: a mail-server connection shared by a batch (see `_deliver`); it is opened here if it is not open yet
    and stays open for the next e-mail. Without it a connection is opened and closed for this one e-mail (as before).
    Subject, text, sender and recipient are unchanged. The exception of a failed attempt is kept on the object as
    `notification.email_exception` (not stored) so the batch can tell a refused e-mail from an unreachable server."""
    notification.email_attempts += 1
    notification.email_exception = None
    try:
        body = render_to_string("notifications/email/notification.txt", {
            "name": notification.recipient.display_name, "message": notification.message,
            "link": f"{settings.SITE_URL}{notification.link}" if notification.link else "",
            "settings_url": f"{settings.SITE_URL}/notifications/settings/", "app_name": settings.APP_NAME})
        if connection is not None:
            connection.open()  # no-op while the batch's connection is open (send_mail then leaves it open)
        send_mail(_subject(notification), body, settings.DEFAULT_FROM_EMAIL, [notification.recipient.email],
                  fail_silently=False, connection=connection)
    except Exception as exc:  # noqa: BLE001 - delivery problems must never break the application
        notification.email_exception = exc
        logger.warning("Notification email %s failed: %s", notification.pk, exc)
        notification.email_status = EmailStatus.FAILED
        notification.email_error = f"{type(exc).__name__}: {exc}"[:255]
    else:
        notification.email_status = EmailStatus.SENT
        notification.email_sent_at = timezone.now()
        notification.email_error = ""
    notification.save(update_fields=["email_status", "email_sent_at", "email_attempts", "email_error", "updated_at"])
    return notification.email_status == EmailStatus.SENT


def deliver_now(pks):
    """Immediate mode, after the change is committed: hand the emails to the background sender (default), or send
    them here when NOTIFICATION_EMAIL_BACKGROUND is off (see apps/notifications/sender.py, audit ARCH-002)."""
    if getattr(settings, "NOTIFICATION_EMAIL_BACKGROUND", False):
        from apps.notifications.sender import sender

        sender.submit(pks)
        return None
    return send_emails(pks)


# A claim older than this is taken to belong to a sender that stopped (process ended while sending); the email is
# then sent again by `send_pending`. One email takes at most EMAIL_TIMEOUT (10 s) to hand to the mail server.
SENDING_STALE_AFTER = timedelta(minutes=15)


def _claim(notification, allowed):
    """Mark the notification as being sent, but only if its status is still one of `allowed` (one UPDATE).

    The background sender (immediate mode) and the `send_pending_notifications` job both pick up waiting emails; the
    claim makes sure only one of them sends each email, even when both run at the same moment (audit ARCH-005, Dec
    2026). Returns False when another sender got there first."""
    now = timezone.now()
    claimed = Notification.objects.filter(pk=notification.pk, email_status__in=allowed).filter(
        ~Q(email_status=EmailStatus.SENDING) | Q(updated_at__lt=now - SENDING_STALE_AFTER)
    ).update(email_status=EmailStatus.SENDING, updated_at=now)
    if claimed:
        notification.email_status = EmailStatus.SENDING
    return bool(claimed)


# After this many e-mails in a row fail because the mail server cannot be reached, a run stops; the e-mails it did not
# try keep their status and the scheduled job retries them later.
MAX_CONNECTION_FAILURES_IN_A_ROW = 3


def is_connection_problem(exc):
    """True when `exc` says the mail server is unreachable or dropped the connection, False when the server refused
    this one e-mail (bad address, message rejected) or the e-mail could not be built. smtplib's errors all derive from
    OSError, so the per-message refusals are excluded first."""
    if isinstance(exc, (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, smtplib.SMTPAuthenticationError,
                        smtplib.SMTPNotSupportedError)):
        return True
    if isinstance(exc, smtplib.SMTPException):
        return False  # SMTPRecipientsRefused, SMTPSenderRefused, SMTPDataError, ...: this e-mail only
    return isinstance(exc, (OSError, socket.timeout, TimeoutError))


def _close(connection):
    try:
        connection.close()
    except Exception:  # noqa: BLE001 - closing a broken connection must not stop the run
        logger.debug("Closing the mail connection failed", exc_info=True)


def _deliver(notifications, allowed):
    """Claim and send each notification, sharing one mail-server connection for up to NOTIFICATION_EMAIL_BATCH_SIZE
    e-mails (audit/load test 15 Dec 2026: one connection per e-mail before). Returns (tried, sent).

    Safety rules: each e-mail is claimed just before it is sent and its result is saved right after it (as before), so
    a stopped process loses at most the one claim in progress (retried by the job after SENDING_STALE_AFTER) and nothing
    is sent twice; a failed e-mail is recorded as failed (retried by the job up to NOTIFICATION_EMAIL_MAX_ATTEMPTS) and
    the connection is reopened for the next one, so one bad e-mail does not stop the others; when the mail server
    itself is unreachable for MAX_CONNECTION_FAILURES_IN_A_ROW e-mails in a row the run stops early instead of using up
    every e-mail's attempts."""
    batch_size = getattr(settings, "NOTIFICATION_EMAIL_BATCH_SIZE", 100)
    connection, in_connection, failures_in_row = None, 0, 0
    tried = sent = 0
    try:
        for notification in notifications:
            if not _claim(notification, allowed):
                continue  # sent (or being sent) by another sender since it was read
            if connection is None or in_connection >= batch_size:
                if connection is not None:
                    _close(connection)
                connection, in_connection = get_connection(fail_silently=False), 0
            tried += 1
            in_connection += 1
            if send_email(notification, connection=connection):
                sent += 1
                failures_in_row = 0
                continue
            _close(connection)  # start the next e-mail on a fresh connection, whatever went wrong
            connection = None
            if is_connection_problem(getattr(notification, "email_exception", None)):
                failures_in_row += 1
                if failures_in_row >= MAX_CONNECTION_FAILURES_IN_A_ROW:
                    logger.warning("Mail server unreachable (%s failures in a row); the rest is retried later.",
                                   failures_in_row)
                    break
            else:
                failures_in_row = 0
    finally:
        if connection is not None:
            _close(connection)
    return tried, sent


def send_emails(pks):
    waiting = [EmailStatus.PENDING, EmailStatus.FAILED]
    return _deliver(Notification.objects.filter(pk__in=pks, email_status__in=waiting).select_related("recipient"),
                    waiting)[1]


def send_pending(max_attempts=None):
    """Retry emails that are pending or failed, and claims left by a sender that stopped (management command)."""
    max_attempts = max_attempts or settings.NOTIFICATION_EMAIL_MAX_ATTEMPTS
    waiting = [EmailStatus.PENDING, EmailStatus.FAILED, EmailStatus.SENDING]
    stale = timezone.now() - SENDING_STALE_AFTER
    qs = (Notification.objects.filter(email_status__in=waiting, email_attempts__lt=max_attempts)
          .exclude(email_status=EmailStatus.SENDING, updated_at__gte=stale).select_related("recipient"))
    return _deliver(qs, waiting)


# ------------------------------------------------------------------ reading
def unread_count(user):
    return Notification.objects.filter(recipient=user, is_read=False).count()


def mark_read(notification):
    if not notification.is_read:
        notification.is_read = True
        notification.read_at = timezone.now()
        notification.save(update_fields=["is_read", "read_at", "updated_at"])


def mark_all_read(user):
    return Notification.objects.filter(recipient=user, is_read=False).update(
        is_read=True, read_at=timezone.now(), updated_at=timezone.now())
