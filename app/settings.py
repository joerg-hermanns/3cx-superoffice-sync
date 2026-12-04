"""Einstellungen aus Umgebungsvariablen (.env)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on", "ja")


@dataclass(frozen=True)
class Settings:
    admin_username: str
    admin_password_hash: str
    secret_key: str
    data_dir: Path
    cookie_secure: bool
    session_hours: int
    tz: ZoneInfo

    def validate(self) -> None:
        problems = []
        if not self.admin_username:
            problems.append("ADMIN_USERNAME ist nicht gesetzt")
        if not self.admin_password_hash.startswith("pbkdf2_sha256:"):
            problems.append(
                "ADMIN_PASSWORD_HASH fehlt oder ist ungültig "
                "(erzeugen mit: python -m app.hashpw)"
            )
        if len(self.secret_key) < 32:
            problems.append(
                "SECRET_KEY fehlt oder ist zu kurz (mind. 32 Zeichen, "
                "erzeugen mit: python -m app.hashpw --secret)"
            )
        if problems:
            raise RuntimeError("Konfigurationsfehler in .env:\n  - " + "\n  - ".join(problems))


def load_settings() -> Settings:
    tz_name = os.environ.get("TZ", "Europe/Berlin") or "Europe/Berlin"
    try:
        tz = ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError):
        tz = ZoneInfo("Europe/Berlin")
    try:
        hours = int(os.environ.get("SESSION_HOURS", "8"))
    except ValueError:
        hours = 8
    return Settings(
        admin_username=os.environ.get("ADMIN_USERNAME", "").strip(),
        admin_password_hash=os.environ.get("ADMIN_PASSWORD_HASH", "").strip().strip("'\""),
        secret_key=os.environ.get("SECRET_KEY", "").strip().strip("'\""),
        data_dir=Path(os.environ.get("DATA_DIR", "./data")),
        cookie_secure=_bool(os.environ.get("COOKIE_SECURE"), False),
        session_hours=max(1, hours),
        tz=tz,
    )


settings = load_settings()
