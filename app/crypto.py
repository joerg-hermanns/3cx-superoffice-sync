"""Passwort-Hashing (PBKDF2) und symmetrische Verschlüsselung der API-Secrets."""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

from cryptography.fernet import Fernet, InvalidToken

PBKDF2_ITERATIONS = 600_000
ENC_PREFIX = "enc:"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str, iterations: int = PBKDF2_ITERATIONS) -> str:
    """Format: pbkdf2_sha256:<iterationen>:<salt>:<hash>  (bewusst ohne '$',
    damit docker compose den Wert in der .env nicht interpoliert)."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256:{iterations}:{_b64(salt)}:{_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, iterations, salt, expected = stored.strip().split(":")
        if algo != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac("sha256", password.encode(), _unb64(salt), int(iterations))
        return hmac.compare_digest(digest, _unb64(expected))
    except Exception:
        return False


class SecretBox:
    """Verschlüsselt Secrets (Fernet / AES-128-CBC + HMAC) mit einem aus SECRET_KEY
    abgeleiteten Schlüssel."""

    def __init__(self, secret_key: str):
        key = hashlib.sha256(b"3cx-superoffice-sync/secretbox/v1:" + secret_key.encode()).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(key))

    def encrypt(self, value: str) -> str:
        if not value:
            return ""
        return ENC_PREFIX + self._fernet.encrypt(value.encode()).decode()

    def decrypt(self, value: str) -> str:
        """Wirft ValueError, wenn der Wert nicht entschlüsselt werden kann."""
        if not value:
            return ""
        if not value.startswith(ENC_PREFIX):
            return value  # (noch) unverschlüsselt
        try:
            return self._fernet.decrypt(value[len(ENC_PREFIX):].encode()).decode()
        except InvalidToken as exc:
            from .i18n import t  # erst hier importieren: crypto wird auch ohne Webinterface benutzt (hashpw)
            raise ValueError(t("Secret cannot be decrypted (SECRET_KEY changed?)")) from exc
