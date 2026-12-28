"""Opt-in passphrase-based encryption for cloud backups (PBKDF2-HMAC-SHA256 + Fernet).

Encryption is strictly opt-in: when `BACKUP_PASSPHRASE` is not set, backups stay
in standard unencrypted SQLite/zip format for full backward compatibility.
"""

from __future__ import annotations

import base64
import os
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

_MAGIC_HEADER = b"PDENC1"
_SALT_LEN = 16
_PBKDF2_ITERATIONS = 390_000


def get_backup_passphrase(explicit: str | None = None) -> str | None:
    """Return configured backup passphrase from explicit arg, env var, or local `.env`."""
    if explicit is not None:
        cleaned = str(explicit).strip()
        return cleaned or None
    val = os.environ.get("BACKUP_PASSPHRASE")
    if not val:
        try:
            from dotenv import load_dotenv
            from config import BASE_DIR

            env_path = BASE_DIR / ".env"
            if env_path.exists():
                load_dotenv(dotenv_path=env_path, override=False)
                val = os.environ.get("BACKUP_PASSPHRASE")
        except Exception:
            pass
    cleaned = str(val or "").strip()
    return cleaned or None


def _derive_fernet(passphrase: str, salt: bytes) -> Fernet:
    if not passphrase:
        raise ValueError("Backup passphrase must not be empty.")
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=_PBKDF2_ITERATIONS,
    )
    key = base64.urlsafe_b64encode(kdf.derive(passphrase.encode("utf-8")))
    return Fernet(key)


def is_encrypted_bytes(data: bytes) -> bool:
    """Return True if raw bytes start with the portfolio-dashboard encryption header."""
    return data.startswith(_MAGIC_HEADER)


def is_encrypted_file(path: Path | str) -> bool:
    """Return True if a file exists and starts with the portfolio-dashboard encryption header."""
    p = Path(path)
    if not p.exists() or not p.is_file():
        return False
    with p.open("rb") as fh:
        return fh.read(len(_MAGIC_HEADER)) == _MAGIC_HEADER


def encrypt_bytes(data: bytes, passphrase: str) -> bytes:
    """Encrypt bytes with PBKDF2-HMAC-SHA256 + Fernet authenticated encryption."""
    salt = os.urandom(_SALT_LEN)
    fernet = _derive_fernet(passphrase, salt)
    token = fernet.encrypt(data)
    return _MAGIC_HEADER + salt + token


def decrypt_bytes(payload: bytes, passphrase: str) -> bytes:
    """Decrypt bytes created by `encrypt_bytes`, raising ValueError on bad key/payload."""
    min_len = len(_MAGIC_HEADER) + _SALT_LEN
    if len(payload) <= min_len or not payload.startswith(_MAGIC_HEADER):
        raise ValueError("File is not a valid encrypted portfolio backup.")
    salt = payload[len(_MAGIC_HEADER):min_len]
    token = payload[min_len:]
    fernet = _derive_fernet(passphrase, salt)
    try:
        return fernet.decrypt(token)
    except InvalidToken as exc:
        raise ValueError("Incorrect BACKUP_PASSPHRASE or corrupted backup file.") from exc


def _atomic_write_private(dst_p: Path, payload: bytes) -> Path:
    dst_p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(dst_p.parent), suffix=".tmp")
    tmp_p = Path(tmp_name)
    try:
        os.chmod(tmp_p, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
        os.replace(tmp_p, dst_p)
        os.chmod(dst_p, 0o600)
    except Exception:
        tmp_p.unlink(missing_ok=True)
        raise
    return dst_p


def encrypt_file(src: Path | str, dst: Path | str, passphrase: str) -> Path:
    """Encrypt `src` file to `dst` atomically with 0600 permissions."""
    encrypted = encrypt_bytes(Path(src).read_bytes(), passphrase)
    return _atomic_write_private(Path(dst), encrypted)


def decrypt_file(src: Path | str, dst: Path | str, passphrase: str) -> Path:
    """Decrypt `src` file to `dst` atomically with 0600 permissions."""
    decrypted = decrypt_bytes(Path(src).read_bytes(), passphrase)
    return _atomic_write_private(Path(dst), decrypted)
