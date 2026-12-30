"""Tests for the VAPT remediation (Dec 2026).

F-01  TIFF stays out of the allowed upload types, so the Pillow TIFF weakness cannot be reached.
F-02  The upload virus-scan runs the scanner directly (argument list), never through a shell.
F-03  Turning HSTS on (DJANGO_HSTS_SECONDS>0) also turns on includeSubDomains and preload by default.
F-06  Optional at-rest encryption of backups: encrypt on write, verify, restore, and the decrypt helper.
(F-04 MFA and F-05 password length are covered elsewhere; F-05 in tests/test_accounts_password_length.py.)
"""
import io
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock, skipIf

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection
from django.test import TestCase, TransactionTestCase, override_settings

from apps.common import uploads
from apps.common.uploads import validate_upload
from apps.operations import crypto
from apps.operations import services as ops
from apps.vendors.models import Vendor


# ------------------------------------------------------------------ F-01 Pillow / TIFF
class TiffNotAcceptedTests(TestCase):
    # A real little-endian TIFF header; must be refused before any image library sees it.
    TIFF = b"II*\x00" + b"\x00" * 64

    def test_tiff_extension_is_refused(self):
        for name in ("photo.tif", "photo.tiff"):
            with self.assertRaisesMessage(ValidationError, "is not allowed"):
                validate_upload(SimpleUploadedFile(name, self.TIFF))

    def test_tiff_not_in_allowed_types(self):
        self.assertNotIn(".tif", uploads.ALLOWED_TYPES)
        self.assertNotIn(".tiff", uploads.ALLOWED_TYPES)


# ------------------------------------------------------------------ F-02 no shell in virus scan
class ScanNoShellTests(TestCase):
    def test_scan_runs_without_a_shell(self):
        with override_settings(UPLOAD_SCAN_COMMAND="clamscan --no-summary"):
            with mock.patch("apps.common.uploads.subprocess.run") as run:
                run.return_value = mock.Mock(returncode=0)
                validate_upload(SimpleUploadedFile("ok.pdf", b"%PDF-1.4"))
            args, kwargs = run.call_args
            self.assertIsInstance(args[0], list)                      # argument list, not a string
            self.assertEqual(args[0][:2], ["clamscan", "--no-summary"])
            self.assertTrue(args[0][-1].endswith(".pdf"))            # our temp file appended as its own arg
            self.assertNotIn("shell", kwargs)                         # shell=True is gone

    def test_path_token_with_spaces_stays_one_argument(self):
        with override_settings(UPLOAD_SCAN_COMMAND='scan --file {path}'):
            with mock.patch("apps.common.uploads.subprocess.run") as run:
                run.return_value = mock.Mock(returncode=0)
                validate_upload(SimpleUploadedFile("ok.pdf", b"%PDF-1.4"))
            argv = run.call_args[0][0]
            self.assertEqual(argv[0], "scan")
            self.assertEqual(argv[1], "--file")
            self.assertTrue(os.path.exists(argv[2]) is False)  # removed after the call, but it was one token
            self.assertEqual(len(argv), 3)

    def test_shell_metacharacters_are_not_executed(self):
        # With a shell these ';'-separated extra commands would run; without one they are just arguments
        # passed to the scanner program, which ignores them.
        sentinel = Path(tempfile.gettempdir()) / f"vapt_pwned_{os.getpid()}.txt"
        if sentinel.exists():
            sentinel.unlink()
        py = sys.executable
        injected = f'"{py}" -c "import sys; sys.exit(0)" "{{path}}" ; "{py}" -c "open(r\'{sentinel}\',\'w\').close()"'
        with override_settings(UPLOAD_SCAN_COMMAND=injected):
            validate_upload(SimpleUploadedFile("ok.pdf", b"%PDF-1.4"))  # exit 0 -> accepted
        self.assertFalse(sentinel.exists(), "the injected command ran - a shell was used")


# ------------------------------------------------------------------ F-03 HSTS one switch
class HstsOneSwitchTests(TestCase):
    """Settings are read at import, so we check the wiring in a fresh interpreter with the env var set."""

    def _read(self, **env):
        code = ("import django; django.setup();"
                "from django.conf import settings as s;"
                "print(s.SECURE_HSTS_SECONDS, s.SECURE_HSTS_INCLUDE_SUBDOMAINS, s.SECURE_HSTS_PRELOAD)")
        environ = {**os.environ, "DJANGO_SETTINGS_MODULE": "config.settings", **env}
        out = subprocess.check_output([sys.executable, "-c", code], env=environ, text=True).strip()
        return out.split()

    def test_off_by_default(self):
        secs, sub, pre = self._read(DJANGO_HSTS_SECONDS="0")
        self.assertEqual((secs, sub, pre), ("0", "False", "False"))

    def test_on_turns_subdomains_and_preload_on(self):
        secs, sub, pre = self._read(DJANGO_HSTS_SECONDS="31536000")
        self.assertEqual((secs, sub, pre), ("31536000", "True", "True"))

    def test_explicit_override_still_wins(self):
        secs, sub, pre = self._read(DJANGO_HSTS_SECONDS="31536000", DJANGO_HSTS_INCLUDE_SUBDOMAINS="false")
        self.assertEqual((sub, pre), ("False", "True"))


# ------------------------------------------------------------------ F-06 backup encryption
KEY = "a-test-backup-passphrase-123"


@skipIf(connection.vendor != "sqlite", "restore round-trip is exercised on SQLite")
class BackupEncryptionTests(TransactionTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.override = override_settings(
            BACKUP_DIR=self.tmp / "backups", MEDIA_ROOT=self.tmp / "media",
            BACKUP_KEEP=3, BACKUP_ENCRYPTION_KEY=KEY)
        self.override.enable()
        (self.tmp / "media" / "vendor_documents").mkdir(parents=True)
        (self.tmp / "media" / "vendor_documents" / "a.pdf").write_bytes(b"%PDF-1.4 secret")

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_backup_is_encrypted_with_no_plaintext_left(self):
        Vendor.objects.create(name="Secret Vendor")
        folder = ops.create_backup()
        self.assertTrue((folder / ("db.sqlite3" + crypto.ENC_SUFFIX)).exists())
        self.assertTrue((folder / ("media.zip" + crypto.ENC_SUFFIX)).exists())
        self.assertFalse((folder / "db.sqlite3").exists())
        self.assertFalse((folder / "media.zip").exists())
        import json
        manifest = json.loads((folder / "manifest.json").read_text())
        self.assertTrue(manifest["encrypted"])
        # the encrypted bytes do not contain the plaintext marker
        self.assertNotIn(b"%PDF-1.4 secret", (folder / ("media.zip" + crypto.ENC_SUFFIX)).read_bytes())
        ops.verify_backup(folder)  # passes: checksums are over the decrypted data

    def test_restore_roundtrip_from_encrypted_backup(self):
        Vendor.objects.create(name="Before")
        folder = ops.create_backup()
        Vendor.objects.create(name="After")
        (self.tmp / "media" / "vendor_documents" / "a.pdf").unlink()
        call_command("restore", folder.name, "--yes", stdout=io.StringIO())
        self.assertEqual(list(Vendor.objects.values_list("name", flat=True)), ["Before"])
        self.assertTrue((self.tmp / "media" / "vendor_documents" / "a.pdf").exists())
        self.assertEqual((self.tmp / "media" / "vendor_documents" / "a.pdf").read_bytes(), b"%PDF-1.4 secret")

    def test_wrong_passphrase_is_refused(self):
        folder = ops.create_backup(include_media=False)
        with override_settings(BACKUP_ENCRYPTION_KEY="the-wrong-passphrase"):
            with self.assertRaises(ops.OperationError):
                ops.verify_backup(folder)

    def test_missing_passphrase_is_refused(self):
        folder = ops.create_backup(include_media=False)
        with override_settings(BACKUP_ENCRYPTION_KEY=""):
            with self.assertRaisesMessage(ops.OperationError, "encrypted"):
                ops.verify_backup(folder)

    def test_tampering_is_detected(self):
        folder = ops.create_backup(include_media=False)
        enc = folder / ("db.sqlite3" + crypto.ENC_SUFFIX)
        raw = bytearray(enc.read_bytes())
        raw[-1] ^= 0x01  # flip a bit in the last ciphertext record
        enc.write_bytes(bytes(raw))
        with self.assertRaises(ops.OperationError):
            ops.verify_backup(folder)

    def test_backup_decrypt_command(self):
        Vendor.objects.create(name="Secret Vendor")
        folder = ops.create_backup(include_media=False)
        out_dir = self.tmp / "decrypted"
        call_command("backup_decrypt", str(folder), "--out", str(out_dir), stdout=io.StringIO())
        plain = out_dir / "db.sqlite3"
        self.assertTrue(plain.exists())
        import json
        manifest = json.loads((folder / "manifest.json").read_text())
        self.assertEqual(ops._sha256(plain), manifest["files"]["db.sqlite3"]["sha256"])


@skipIf(connection.vendor != "sqlite", "plain-backup default checked once on SQLite")
class BackupPlaintextDefaultTests(TransactionTestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.override = override_settings(
            BACKUP_DIR=self.tmp / "backups", MEDIA_ROOT=self.tmp / "media", BACKUP_KEEP=3,
            BACKUP_ENCRYPTION_KEY="")
        self.override.enable()
        (self.tmp / "media").mkdir(parents=True)

    def tearDown(self):
        self.override.disable()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_no_key_means_plain_files(self):
        folder = ops.create_backup(include_media=False)
        self.assertTrue((folder / "db.sqlite3").exists())
        self.assertFalse((folder / ("db.sqlite3" + crypto.ENC_SUFFIX)).exists())
        import json
        self.assertFalse(json.loads((folder / "manifest.json").read_text())["encrypted"])
