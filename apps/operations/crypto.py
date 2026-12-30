"""At-rest encryption for backup files (VAPT F-06).

Streaming AES-256-GCM. A backup file is encrypted into a `.enc` file made of length-prefixed GCM records so
that arbitrarily large media archives never have to be held in memory. The key is derived from the
administrator's passphrase (settings.BACKUP_ENCRYPTION_KEY) with PBKDF2-HMAC-SHA256 and a random per-file salt
stored in the file header. Each record carries its chunk index and a final-chunk flag as additional
authenticated data, so truncation, reordering or tampering is detected on decryption.

This module is only used when a passphrase is configured; without one, backups stay as plain files.
"""
from __future__ import annotations

import os
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from cryptography.hazmat.primitives import hashes

MAGIC = b"TGBK1\n"          # file marker + format version
CHUNK = 64 * 1024           # plaintext bytes per record
KDF_ITERATIONS = 200_000
SALT_LEN = 16
NONCE_BASE_LEN = 8          # + 4-byte big-endian counter = 12-byte GCM nonce
ENC_SUFFIX = ".enc"


class BackupCryptoError(Exception):
    """Raised when an encrypted backup cannot be read, decrypted or verified."""


def _derive_key(passphrase: str, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=salt, iterations=KDF_ITERATIONS)
    return kdf.derive(passphrase.encode("utf-8"))


def encrypt_file(src: Path, dst: Path, passphrase: str) -> Path:
    """Encrypt `src` into `dst` (streaming). Returns `dst`."""
    if not passphrase:
        raise BackupCryptoError("No backup encryption passphrase configured.")
    src, dst = Path(src), Path(dst)
    salt = os.urandom(SALT_LEN)
    nonce_base = os.urandom(NONCE_BASE_LEN)
    aes = AESGCM(_derive_key(passphrase, salt))
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        fout.write(MAGIC)
        fout.write(salt)
        fout.write(nonce_base)
        index = 0
        while True:
            chunk = fin.read(CHUNK)
            last = len(chunk) < CHUNK  # a final (possibly empty) record always terminates the stream
            nonce = nonce_base + index.to_bytes(4, "big")
            aad = bytes([1 if last else 0]) + index.to_bytes(4, "big")
            token = aes.encrypt(nonce, chunk, aad)
            fout.write(bytes([1 if last else 0]))
            fout.write(len(token).to_bytes(4, "big"))
            fout.write(token)
            index += 1
            if last:
                break
    return dst


def decrypt_file(src: Path, dst: Path, passphrase: str) -> Path:
    """Decrypt an `.enc` file `src` into `dst` (streaming). Returns `dst`."""
    if not passphrase:
        raise BackupCryptoError("No backup encryption passphrase configured.")
    src, dst = Path(src), Path(dst)
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        if fin.read(len(MAGIC)) != MAGIC:
            raise BackupCryptoError(f"{src.name} is not a recognised encrypted backup file.")
        salt = fin.read(SALT_LEN)
        nonce_base = fin.read(NONCE_BASE_LEN)
        if len(salt) != SALT_LEN or len(nonce_base) != NONCE_BASE_LEN:
            raise BackupCryptoError(f"{src.name} is truncated (bad header).")
        aes = AESGCM(_derive_key(passphrase, salt))
        index = 0
        seen_final = False
        while True:
            flag = fin.read(1)
            if not flag:
                break
            length_raw = fin.read(4)
            if len(length_raw) != 4:
                raise BackupCryptoError(f"{src.name} is truncated.")
            token = fin.read(int.from_bytes(length_raw, "big"))
            nonce = nonce_base + index.to_bytes(4, "big")
            aad = flag + index.to_bytes(4, "big")
            try:
                plain = aes.decrypt(nonce, token, aad)
            except Exception as exc:  # InvalidTag etc. - wrong passphrase or tampering
                raise BackupCryptoError(
                    f"{src.name} could not be decrypted (wrong passphrase or the file was changed)."
                ) from exc
            fout.write(plain)
            index += 1
            if flag == b"\x01":
                seen_final = True
                break
        if not seen_final:
            raise BackupCryptoError(f"{src.name} is incomplete (missing final record).")
    return dst
