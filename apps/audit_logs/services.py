"""Audit helpers used by every module.

Typical use in a view/service (inside the request transaction):

    log_action(actor=request.user, action=AuditAction.CREATE, obj=ticket, request=request)
    log_changes(actor=request.user, obj=user, changes=form_changes(form), request=request)
"""
import ipaddress
import math
from datetime import timedelta

from django import forms
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone

from .models import AuditAction, AuditLog, AuditSource, LoginEvent, LoginHistory

ROLE_KEYS = {"roles", "groups"}
PERMISSION_KEYS = {"permissions", "user_permissions", "is_superuser", "is_staff"}
SENSITIVE_MARKERS = ("password", "secret", "token")


def _valid_ip(value):
    """The address in `value` ("10.1.1.5", "10.1.1.5:51234" as IIS writes it, "2001:db8::1", "[2001:db8::1]:51234") or None."""
    text = (value or "").strip()
    if text.startswith("["):
        text = text[1:].split("]", 1)[0]
    elif text.count(":") == 1:
        text = text.split(":", 1)[0]
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None


def get_client_ip(request):
    """Client IP. X-Forwarded-For is only honoured when AUDIT_TRUST_X_FORWARDED_FOR is enabled.

    The header is read from the end: every proxy adds the address it was called from as the last entry, while anything
    before it can be typed by the visitor himself. Reading the first entry let one address pass as many and escape the
    per-address sign-in lockout (audit SEC-014, Dec 2026). The proxy's own address is skipped."""
    if request is None:
        return None
    remote = _valid_ip(request.META.get("REMOTE_ADDR"))
    if getattr(settings, "AUDIT_TRUST_X_FORWARDED_FOR", False):
        for entry in reversed(request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")):
            ip = _valid_ip(entry)
            if ip is None:
                break  # not an address: do not trust anything before it
            if ip != remote:
                return ip
    return remote


def get_user_agent(request):
    return (request.META.get("HTTP_USER_AGENT", "") if request is not None else "")[:255]


def _is_sensitive(name):
    return any(marker in name.lower() for marker in SENSITIVE_MARKERS)


def display_value(value):
    """JSON-safe, human-readable representation of a value."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, (list, tuple, set)) or hasattr(value, "model") and hasattr(value, "all"):
        items = value.all() if hasattr(value, "all") else value
        return sorted(str(v) for v in items)
    return str(value)


def _field_display(field, value):
    """Like display_value but resolves primary keys of choice fields to names."""
    if isinstance(field, forms.ModelMultipleChoiceField):
        pks = [getattr(v, "pk", v) for v in (value or [])]
        return sorted(str(o) for o in field.queryset.model._default_manager.filter(pk__in=pks))
    if isinstance(field, forms.ModelChoiceField):
        if value in (None, ""):
            return None
        if hasattr(value, "pk"):
            return str(value)
        obj = field.queryset.model._default_manager.filter(pk=value).first()
        return str(obj) if obj else None
    if value == "":
        return None
    return display_value(value)


def form_changes(form, *, creating=False, exclude=()):
    """{field: [old, new]} from a validated ModelForm. Call BEFORE saving the form.

    creating=True records every filled-in field as [None, value]. Password-like fields are skipped.
    """
    changes = {}
    names = form.fields.keys() if creating else form.changed_data
    for name in names:
        if name in exclude or _is_sensitive(name) or name not in form.cleaned_data:
            continue
        field = form.fields[name]
        new = _field_display(field, form.cleaned_data[name])
        if creating:
            if new in (None, "", []):
                continue
            changes[name] = [None, new]
        else:
            old = _field_display(field, form.get_initial_for_field(field, name))
            if old != new:
                changes[name] = [old, new]
    return changes


def snapshot_diff(old, new):
    """Diff two {field: value} dicts into {field: [old, new]} (sensitive keys skipped)."""
    out = {}
    for key in set(old) | set(new):
        if _is_sensitive(key):
            continue
        a, b = display_value(old.get(key)), display_value(new.get(key))
        if a != b:
            out[key] = [a, b]
    return out


def log_action(*, actor, action, obj=None, object_repr="", changes=None, request=None,
               source=AuditSource.WEB):
    """Write one audit entry. Raises on failure so the surrounding transaction rolls back."""
    actor = actor if getattr(actor, "is_authenticated", False) else None
    content_type = object_id = None
    if obj is not None:
        content_type = ContentType.objects.get_for_model(obj, for_concrete_model=False)
        object_id = str(obj.pk) if obj.pk is not None else ""
        object_repr = object_repr or str(obj)
    clean_changes = {k: v for k, v in (changes or {}).items() if not _is_sensitive(k)}
    return AuditLog.objects.create(
        actor=actor,
        actor_username=actor.get_username() if actor else "system",
        action=action,
        source=source,
        content_type=content_type,
        object_id=object_id or "",
        object_repr=(object_repr or "")[:255],
        changes=clean_changes,
        ip_address=get_client_ip(request),
        user_agent=get_user_agent(request),
    )


def log_changes(*, actor, obj, changes, request=None, creating=False, source=AuditSource.WEB):
    """Log a set of field changes, splitting role and permission changes into their own entries.

    Nothing is written when there are no changes (and the object is not being created).
    """
    if creating:
        return [log_action(actor=actor, action=AuditAction.CREATE, obj=obj, changes=changes,
                           request=request, source=source)]
    roles = {k: v for k, v in changes.items() if k in ROLE_KEYS}
    perms = {k: v for k, v in changes.items() if k in PERMISSION_KEYS}
    rest = {k: v for k, v in changes.items() if k not in ROLE_KEYS | PERMISSION_KEYS}
    entries = []
    for action, subset in ((AuditAction.UPDATE, rest), (AuditAction.ROLE_CHANGE, roles),
                           (AuditAction.PERMISSION_CHANGE, perms)):
        if subset:
            entries.append(log_action(actor=actor, action=action, obj=obj, changes=subset,
                                      request=request, source=source))
    return entries


def record_login_event(*, event, request=None, user=None, username=""):
    return LoginHistory.objects.create(
        user=user if getattr(user, "pk", None) else None,
        username_attempted=(username or (user.get_username() if user else ""))[:150],
        event=event,
        ip_address=get_client_ip(request),
        user_agent=get_user_agent(request),
    )


def format_change_value(value):
    if value is None or value == [] or value == "":
        return "—"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return str(value)


def change_rows(log):
    """Rows (field, old, new) for display on the detail page."""
    rows = []
    for field, pair in (log.changes or {}).items():
        old, new = (pair + [None, None])[:2] if isinstance(pair, list) else (None, pair)
        rows.append((field.replace("_", " ").capitalize(), format_change_value(old), format_change_value(new)))
    return rows


# ------------------------------------------------------------------ sign-in lockout (Phase 10)
def lockout_state(username, request=None, now=None):
    """(locked, minutes_left) for a sign-in attempt.

    Counts "failed sign-in" rows in the last LOGIN_LOCKOUT_MINUTES: per username (only failures after that
    user's last successful sign-in) and per client address. Both limits come from settings; 0 disables one.
    """
    now = now or timezone.now()
    window = timedelta(minutes=settings.LOGIN_LOCKOUT_MINUTES)
    since = now - window
    failures = LoginHistory.objects.filter(event=LoginEvent.FAILED, created_at__gte=since)
    oldest = None
    name = (username or "").strip()
    if name and settings.LOGIN_FAILURE_LIMIT:
        # This name's sign-in events inside the window, newest first (one look-up on the created_at index; the event
        # type is checked here, not in SQL, so that SQLite does not pick the event index instead). Only a
        # successful sign-in inside the window can change the count - failures before `since` are not counted anyway -
        # so this gives the same decision as before, which read every successful sign-in ever made under the name
        # (26 ms at 200,000 rows and growing; audit QUERY-010, Dec 2026).
        events = list(LoginHistory.objects.filter(created_at__gte=since, username_attempted__iexact=name)
                      .order_by("-created_at").values_list("event", "created_at"))
        last_ok = next((at for event, at in events if event == LoginEvent.LOGIN), None)
        times = [at for event, at in events
                 if event == LoginEvent.FAILED and (last_ok is None or at > last_ok)][:settings.LOGIN_FAILURE_LIMIT]
        if len(times) >= settings.LOGIN_FAILURE_LIMIT:
            oldest = times[-1]
    ip = get_client_ip(request)
    if ip and settings.LOGIN_IP_FAILURE_LIMIT:
        times = list(failures.filter(ip_address=ip).order_by("-created_at")
                     .values_list("created_at", flat=True)[:settings.LOGIN_IP_FAILURE_LIMIT])
        if len(times) >= settings.LOGIN_IP_FAILURE_LIMIT:
            oldest = max(oldest, times[-1]) if oldest else times[-1]
    if oldest is None:
        return False, 0
    left = (oldest + window - now).total_seconds() / 60
    return True, max(1, math.ceil(left))
