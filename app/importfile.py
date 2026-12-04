"""Datenquelle "Datei": CSV- oder Excel-Export einer SuperOffice-Selektion."""
from __future__ import annotations

import csv
import datetime as dt
import io
import re
from pathlib import Path
from typing import Any

from .settings import settings

MAX_BYTES = 20 * 1024 * 1024
MAX_ROWS = 100_000
EXTENSIONS = {".csv", ".txt", ".xlsx"}


class ImportError_(Exception):
    pass


def import_dir() -> Path:
    path = settings.data_dir / "import"
    path.mkdir(parents=True, exist_ok=True)
    return path


def current_file() -> Path | None:
    for p in sorted(import_dir().glob("current.*")):
        if p.suffix.lower() in EXTENSIONS:
            return p
    return None


def store_upload(filename: str, content: bytes) -> tuple[Path, list[str], list[dict[str, str]]]:
    """Prüft die Datei und ersetzt erst danach die bisherige Importdatei."""
    ext = Path(filename or "").suffix.lower()
    if ext not in EXTENSIONS:
        raise ImportError_("Nur .csv- oder .xlsx-Dateien werden unterstützt "
                           "(alte .xls-Dateien bitte in Excel als .xlsx speichern)")
    if len(content) > MAX_BYTES:
        raise ImportError_("Datei ist größer als 20 MB")
    tmp = import_dir() / f"upload.tmp{ext}"
    tmp.write_bytes(content)
    try:
        headers, rows = read_rows(tmp)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    if not rows:
        tmp.unlink(missing_ok=True)
        raise ImportError_("Die Datei enthält keine Datensätze")
    for old in import_dir().glob("current.*"):
        old.unlink()
    target = import_dir() / f"current{ext}"
    tmp.replace(target)
    return target, headers, rows


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (dt.datetime, dt.date)):
        return value.isoformat()
    return str(value).strip()


def _unique_headers(raw: list[Any]) -> list[str]:
    headers: list[str] = []
    for i, h in enumerate(raw, start=1):
        name = _cell(h) or f"Spalte {i}"
        base, n = name, 2
        while name in headers:
            name, n = f"{base} ({n})", n + 1
        headers.append(name)
    return headers


def _to_dicts(table: list[list[Any]]) -> tuple[list[str], list[dict[str, str]]]:
    table = [r for r in table if any(_cell(c) for c in r)]
    if not table:
        return [], []
    headers = _unique_headers(list(table[0]))
    rows = []
    for r in table[1:MAX_ROWS + 1]:
        cells = [_cell(c) for c in r]
        rows.append({h: (cells[i] if i < len(cells) else "") for i, h in enumerate(headers)})
    return headers, rows


def read_rows(path: Path) -> tuple[list[str], list[dict[str, str]]]:
    if path.suffix.lower() == ".xlsx":
        try:
            from openpyxl import load_workbook
            wb = load_workbook(path, read_only=True, data_only=True)
        except Exception as exc:  # noqa: BLE001
            raise ImportError_(f"Excel-Datei kann nicht gelesen werden: {exc}") from exc
        try:
            table = [list(r) for r in wb.active.iter_rows(values_only=True)]
        finally:
            wb.close()
        return _to_dicts(table)

    raw = path.read_bytes()
    for enc in ("utf-8-sig", "cp1252"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    first = text.splitlines()[0] if text else ""
    delim = max(";,\t", key=first.count) if first else ";"
    table = list(csv.reader(io.StringIO(text), delimiter=delim))
    return _to_dicts(table)


# --- Zuordnung vorschlagen ------------------------------------------------------------

def _norm(text: str) -> str:
    return re.sub(r"[^a-z0-9äöüß]", "", text.lower())


# Reihenfolge ist wichtig: Telefonfelder zuerst, damit z. B. "Firma Telefon" nicht als Firmenname erkannt wird.
_RULES: list[tuple[str, list[str]]] = [
    ("Mobile2", ["mobil", "handy", "mobile", "cell"]),
    ("BusinessFax", ["fax"]),
    ("Home", ["privat", "private", "=home", "homephone"]),
    ("Business2", ["firmatel", "firmentel", "companyphone", "companytel", "zentrale"]),
    ("Business", ["durchwahl", "direkt", "direct", "telefon", "phone", "=tel"]),
    ("Email", ["mail"]),
    # Adresse (nur für Exchange) – vor Firma, damit z. B. "Firma PLZ" nicht als Firmenname erkannt wird
    ("BusinessStreet", ["straße", "strasse", "street", "anschrift", "adresse", "address"]),
    ("BusinessPostalCode", ["plz", "postleitzahl", "zip", "postalcode", "postcode"]),
    ("BusinessState", ["bundesland", "=state", "=region"]),
    ("BusinessCity", ["=ort", "wohnort", "stadt", "city", "firmaort"]),
    ("BusinessCountry", ["=land", "country", "staat"]),
    ("FirstName", ["vorname", "firstname", "givenname"]),
    ("LastName", ["nachname", "lastname", "surname", "familienname"]),
    ("CompanyName", ["firma", "firmenname", "company", "unternehmen", "organisation", "organization"]),
    ("Department", ["abteilung", "department"]),
    ("Title", ["titel", "title", "position", "funktion", "jobtitle"]),
]
_KEY_NAMES = {"personid", "personenid", "personnr", "personennummer", "personnumber", "id"}


def suggest_mapping(headers: list[str]) -> list[dict[str, str]]:
    used: set[str] = set()
    mapping: list[dict[str, str]] = []
    for field, words in _RULES:
        for h in headers:
            n = _norm(h)
            if h in used or n in _KEY_NAMES or n.endswith("id"):
                continue
            if any((n == w[1:]) if w.startswith("=") else (w in n) for w in words):
                used.add(h)
                mapping.append({"field": field, "template": "{" + h + "}"})
                break
    fields = {m["field"] for m in mapping}
    if not fields & {"FirstName", "LastName"}:
        for h in headers:
            if h not in used and _norm(h) in ("name", "vollständigername", "fullname", "kontaktperson"):
                mapping.append({"field": "LastName", "template": "{" + h + "}"})
                break
    return mapping


def guess_key(headers: list[str]) -> str:
    for h in headers:
        if _norm(h) in _KEY_NAMES:
            return h
    return ""
