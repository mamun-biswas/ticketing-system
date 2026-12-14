"""Create notifications and deliver their emails.

Public API for every module:  notify(recipients=[...], event_type=..., title=..., message=..., link=..., target=obj, actor=user)
In-app notifications are written inside the caller's transaction; emails are sent after it commits and can
never break the caller (failures are stored on the notification and retried by `send_pending_notifications`).
"""
import logging
import re

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.core.mail import send_mail
from django.db import transaction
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


def wants_email(user, event_type):
    if not user.email:
        return False
    pref = get_preference(user)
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
    created, seen = [], set()
    for user in recipients:
        if user is None or user.pk in seen or not user.is_active or (actor is not None and user.pk == actor.pk):
            continue
        seen.add(user.pk)
        created.append(Notification.objects.create(
            recipient=user, event_type=event_type, title=title[:200], message=message[:500], link=safe_link(link),
            content_type=content_type, object_id=str(target.pk) if target is not None else "", actor=actor,
            email_status=EmailStatus.PENDING if wants_email(user, event_type) else EmailStatus.SKIPPED))
    pending = [n.pk for n in created if n.email_status == EmailStatus.PENDING]
    if pending and getattr(settings, "NOTIFICATION_EMAIL_MODE", "immediate") == "immediate":
        transaction.on_commit(lambda: deliver_now(pending))
    # "queue" mode: the emails stay pending; `send_pending_notifications` (scheduled) sends them.
    return created


# ------------------------------------------------------------------ email delivery
def _subject(notification):
    return settings.NOTIFICATION_SUBJECT_PREFIX + re.sub(r"\s+", " ", notification.title).strip()


def send_email(notification):
    """Send one notification email. Never raises: the outcome is stored on the notification."""
    notification.email_attempts += 1
    try:
        body = render_to_string("notifications/email/notification.txt", {
            "name": notification.recipient.display_name, "message": notification.message,
            "link": f"{settings.SITE_URL}{notification.link}" if notification.link else "",
            "settings_url": f"{settings.SITE_URL}/notifications/settings/", "app_name": settings.APP_NAME})
        send_mail(_subject(notification), body, settings.DEFAULT_FROM_EMAIL, [notification.recipient.email], fail_silently=False)
    except Exception as exc:  # noqa: BLE001 - delivery problems must never break the application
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


def send_emails(pks):
    sent = 0
    for notification in Notification.objects.filter(pk__in=pks, email_status__in=[EmailStatus.PENDING, EmailStatus.FAILED]).select_related("recipient"):
        sent += send_email(notification)
    return sent


def send_pending(max_attempts=None):
    """Retry emails that are pending or failed (used by the management command)."""
    max_attempts = max_attempts or settings.NOTIFICATION_EMAIL_MAX_ATTEMPTS
    qs = Notification.objects.filter(email_status__in=[EmailStatus.PENDING, EmailStatus.FAILED],
                                     email_attempts__lt=max_attempts).select_related("recipient")
    total = sent = 0
    for notification in qs:
        total += 1
        sent += send_email(notification)
    return total, sent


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
