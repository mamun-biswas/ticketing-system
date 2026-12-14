"""Export old audit-log and login-history entries to files for long-term archiving (review L8).

Read-only: nothing is deleted - the audit trail stays append-only in the database. The files are JSON Lines (one
entry per line) with a manifest holding row counts and SHA-256 checksums, so an archive can be verified later.
See docs/BACKUP_RESTORE.md, section "Audit log retention".
"""
import hashlib
import json
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.audit_logs.models import AuditAction, AuditLog, AuditSource, LoginHistory
from apps.audit_logs.services import log_action

MIN_DAYS = 90


def _write_jsonl(path, rows):
    digest = hashlib.sha256()
    count = 0
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for row in rows:
            line = json.dumps(row, ensure_ascii=False, default=str, sort_keys=True) + "\n"
            fh.write(line)
            digest.update(line.encode("utf-8"))
            count += 1
    return count, digest.hexdigest()


def _audit_rows(qs):
    for e in qs.select_related("content_type").iterator(chunk_size=2000):
        yield {
            "id": e.pk, "created_at": e.created_at.isoformat(), "actor_id": e.actor_id,
            "actor_username": e.actor_username, "action": e.action, "source": e.source,
            "content_type": f"{e.content_type.app_label}.{e.content_type.model}" if e.content_type else None,
            "object_id": e.object_id, "object_repr": e.object_repr, "changes": e.changes,
            "ip_address": e.ip_address, "user_agent": e.user_agent,
        }


def _login_rows(qs):
    for e in qs.iterator(chunk_size=2000):
        yield {
            "id": e.pk, "created_at": e.created_at.isoformat(), "user_id": e.user_id,
            "username_attempted": e.username_attempted, "event": e.event,
            "ip_address": e.ip_address, "user_agent": e.user_agent,
        }


class Command(BaseCommand):
    help = "Export audit-log and login-history entries older than N days to files (nothing is deleted)."

    def add_arguments(self, parser):
        parser.add_argument("--older-than-days", type=int, default=730,
                            help=f"Export entries older than this many days (default 730, minimum {MIN_DAYS}).")
        parser.add_argument("--out", default="", help="Target folder (default: BACKUP_DIR/audit-archive).")

    def handle(self, *args, **opts):
        days = opts["older_than_days"]
        if days < MIN_DAYS:
            raise CommandError(f"--older-than-days must be at least {MIN_DAYS}.")
        cutoff = timezone.now() - timedelta(days=days)
        stamp = timezone.localtime(cutoff).strftime("%Y-%m-%d")
        base = Path(opts["out"] or Path(settings.BACKUP_DIR) / "audit-archive")
        folder = base / f"until-{stamp}-{timezone.localtime().strftime('%Y%m%d-%H%M%S')}"
        folder.mkdir(parents=True, exist_ok=False)

        audit_qs = AuditLog.objects.filter(created_at__lt=cutoff).order_by("created_at", "id")
        login_qs = LoginHistory.objects.filter(created_at__lt=cutoff).order_by("created_at", "id")
        audit_name, login_name = f"audit-log-until-{stamp}.jsonl", f"login-history-until-{stamp}.jsonl"
        a_rows, a_sha = _write_jsonl(folder / audit_name, _audit_rows(audit_qs))
        l_rows, l_sha = _write_jsonl(folder / login_name, _login_rows(login_qs))
        manifest = {
            "created_at": timezone.now().isoformat(), "app": settings.APP_NAME, "entries_before": cutoff.isoformat(),
            "audit_log": {"file": audit_name, "rows": a_rows, "sha256": a_sha},
            "login_history": {"file": login_name, "rows": l_rows, "sha256": l_sha},
            "note": "Export only - the entries remain in the database (append-only audit trail).",
        }
        (folder / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        log_action(actor=None, action=AuditAction.EXPORT, object_repr="Audit archive",
                   changes={"archive": [None, folder.name], "audit entries": [None, a_rows],
                            "login entries": [None, l_rows]},
                   source=AuditSource.SYSTEM)
        self.stdout.write(f"Exported {a_rows} audit entries and {l_rows} login-history entries older than "
                          f"{stamp} to {folder}")
