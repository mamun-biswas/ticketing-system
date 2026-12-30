"""Secure upload validation shared by all modules (vendor documents, ticket attachments...).

Checks: extension whitelist, size limit, file signature ("magic bytes") matching the extension,
and a sanitised display name. Files are never served from a public URL (see CLAUDE.md).
"""
import logging
import os
import shlex
import subprocess
import tempfile
import unicodedata
from dataclasses import dataclass

from django.conf import settings
from django.core.exceptions import ValidationError

logger = logging.getLogger(__name__)
LEGACY_OFFICE = {".doc", ".xls", ".ppt"}

OLE = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
ZIP = b"PK\x03\x04"

# extension -> (content type, allowed signatures; None = plain text check)
ALLOWED_TYPES = {
    ".pdf": ("application/pdf", (b"%PDF",)),
    ".png": ("image/png", (b"\x89PNG\r\n\x1a\n",)),
    ".jpg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".jpeg": ("image/jpeg", (b"\xff\xd8\xff",)),
    ".docx": ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", (ZIP,)),
    ".xlsx": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", (ZIP,)),
    ".pptx": ("application/vnd.openxmlformats-officedocument.presentationml.presentation", (ZIP,)),
    ".doc": ("application/msword", (OLE,)),
    ".xls": ("application/vnd.ms-excel", (OLE,)),
    ".ppt": ("application/vnd.ms-powerpoint", (OLE,)),
    ".txt": ("text/plain", None),
    ".csv": ("text/csv", None),
}


# Attachment preview: every allowed type has one. "image"/"pdf"/"text" are sent as they are (PDF drawn by pdf.js in
# the page); "document" (Word, Excel, PowerPoint, CSV) is converted on the server - see apps/common/previews.py.
PREVIEW_KINDS = {".png": "image", ".jpg": "image", ".jpeg": "image", ".pdf": "pdf", ".txt": "text",
                 ".csv": "document", ".docx": "document", ".xlsx": "document", ".pptx": "document",
                 ".doc": "document", ".xls": "document", ".ppt": "document"}


def preview_kind(filename):
    """'image', 'pdf', 'text', 'document' or '' (no preview) for a stored file name."""
    return PREVIEW_KINDS.get(os.path.splitext(filename or "")[1].lower(), "")


@dataclass
class ValidatedUpload:
    extension: str
    content_type: str
    display_name: str
    size: int


# Zero-width non-joiner/joiner: needed to write some Bangla (and other Indic) conjuncts correctly.
_JOINERS = {"\u200c", "\u200d"}


def _keep_char(ch):
    """Letters, digits and combining marks of every script, plus a few safe punctuation characters.

    Combining marks (Unicode category M*) matter: Bangla vowel signs (া ি ী ু ে ...), anusvara (ং), hasanta (্) etc.
    are marks, not letters, so a letters-only rule (Python's \\w) used to turn "বাংলা" into "ব__ল_".
    Everything else - path separators, control and bidi-override characters, quotes, symbols - becomes "_".
    """
    if ch in "._- ()" or ch in _JOINERS:
        return True
    return unicodedata.category(ch)[0] in "LNM"


def sanitize_filename(name, max_length=150):
    """Safe display name for an uploaded file, keeping names in any language (e.g. Bangla) intact.

    The name is only shown and used in the download header; files are stored under random names.
    """
    base = os.path.basename(unicodedata.normalize("NFC", name or "").replace("\\", "/"))
    stem, ext = os.path.splitext(base)
    stem = "".join(ch if _keep_char(ch) else "_" for ch in stem).strip(" .") or "file"
    ext = "".join(ch for ch in ext if ch == "." or (ch.isascii() and ch.isalnum()))
    stem = stem[: max_length - len(ext)].rstrip("".join(_JOINERS)) or "file"
    return stem + ext


def content_type_for(filename):
    ext = os.path.splitext(filename or "")[1].lower()
    return ALLOWED_TYPES.get(ext, ("application/octet-stream", None))[0]


def validate_upload(uploaded, *, max_size=None, allowed=None):
    """Validate an UploadedFile; returns ValidatedUpload or raises ValidationError."""
    allowed = allowed or ALLOWED_TYPES
    if not getattr(settings, "UPLOAD_ALLOW_LEGACY_OFFICE", True):
        allowed = {ext: v for ext, v in allowed.items() if ext not in LEGACY_OFFICE}
    max_size = max_size or settings.MAX_UPLOAD_SIZE_BYTES
    name = uploaded.name or ""
    ext = os.path.splitext(name)[1].lower()
    if ext not in allowed:
        allowed_list = ", ".join(sorted(e.lstrip(".") for e in allowed))
        raise ValidationError(f"File type “{ext or 'unknown'}” is not allowed. Allowed: {allowed_list}.")
    if uploaded.size == 0:
        raise ValidationError("The file is empty.")
    if uploaded.size > max_size:
        raise ValidationError(f"The file is too large (maximum {max_size // (1024 * 1024)} MB per file).")
    content_type, signatures = ALLOWED_TYPES[ext]
    head = uploaded.read(8192)
    uploaded.seek(0)
    if signatures is None:
        if b"\x00" in head:
            raise ValidationError("The file does not look like a text file.")
        try:
            head.decode("utf-8")
        except UnicodeDecodeError as exc:
            # a multi-byte character may be cut at the 8 KB boundary
            if exc.start < len(head) - 4:
                raise ValidationError("Text files must be UTF-8 encoded.") from exc
    elif not any(head.startswith(sig) for sig in signatures):
        raise ValidationError("The file content does not match its extension.")
    scan_upload(uploaded, ext)
    return ValidatedUpload(ext, content_type, sanitize_filename(name), uploaded.size)


def scan_upload(uploaded, ext):
    """Run UPLOAD_SCAN_COMMAND (if configured) on a temporary copy; exit code 0 = clean (Phase 10).

    The command comes from the administrator's .env; the only value inserted is the path of our own temporary file
    (a random name), never anything the user typed.
    """
    command = getattr(settings, "UPLOAD_SCAN_COMMAND", "")
    if not command:
        return
    fd, path = tempfile.mkstemp(suffix=ext, prefix="upload-scan-")
    try:
        with os.fdopen(fd, "wb") as fh:
            for chunk in uploaded.chunks():
                fh.write(chunk)
        uploaded.seek(0)
        # Build an argument list and run the scanner directly (no shell). The command template
        # is split into tokens; a {path} token is replaced by our temporary file path, and if the
        # template has no {path} the path is appended as the final argument. Because we never pass
        # the string to a shell, special characters have no special meaning.
        argv = [path if "{path}" in tok else tok for tok in shlex.split(command)]
        if not any("{path}" in tok for tok in shlex.split(command)):
            argv.append(path)
        try:
            result = subprocess.run(argv, capture_output=True,  # noqa: S603
                                    timeout=getattr(settings, "UPLOAD_SCAN_TIMEOUT", 60))
        except subprocess.TimeoutExpired as exc:
            logger.error("Upload scan timed out for %s", uploaded.name)
            raise ValidationError("The file could not be checked for viruses in time. Try again later.") from exc
        except OSError as exc:
            logger.error("Upload scan could not run: %s", exc)
            raise ValidationError("The file could not be checked for viruses. Ask the administrator.") from exc
        if result.returncode != 0:
            logger.warning("Upload rejected by the virus scan (exit %s): %s", result.returncode, uploaded.name)
            raise ValidationError("The file was rejected by the virus scan.")
    finally:
        try:
            os.remove(path)
        except OSError:
            pass
