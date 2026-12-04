"""Hilfsprogramm zum Erzeugen von ADMIN_PASSWORD_HASH und SECRET_KEY.

    python -m app.hashpw            -> fragt Passwort ab, gibt ADMIN_PASSWORD_HASH aus
    python -m app.hashpw --secret   -> gibt einen zufälligen SECRET_KEY aus
"""
from __future__ import annotations

import getpass
import secrets
import sys

from .crypto import hash_password


def main() -> int:
    if "--secret" in sys.argv:
        print(f"SECRET_KEY={secrets.token_urlsafe(48)}")
        return 0
    pw1 = getpass.getpass("Neues Passwort: ")
    if len(pw1) < 10:
        print("Das Passwort muss mindestens 10 Zeichen lang sein.", file=sys.stderr)
        return 1
    pw2 = getpass.getpass("Passwort wiederholen: ")
    if pw1 != pw2:
        print("Die Passwörter stimmen nicht überein.", file=sys.stderr)
        return 1
    print()
    print("In die .env eintragen:")
    print(f"ADMIN_PASSWORD_HASH={hash_password(pw1)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
