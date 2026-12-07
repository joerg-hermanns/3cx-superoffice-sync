"""Export als CSV-Datei im Importformat des 3CX-Firmentelefonbuchs (V20).

Format laut offizieller 3CX-Beispieldatei (ImportCompanyPhonebookSampleV20.csv):
Komma als Trennzeichen, CRLF-Zeilenenden, kein BOM, Kopfzeile:
    FirstName,LastName,Company,Mobile,Mobile2,Home,Title,Business,Business2,Email,Other,BusinessFax,Department,Pager
"""
from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .i18n import t
from .settings import settings

COLUMNS = ["FirstName", "LastName", "Company", "Mobile", "Mobile2", "Home", "Title", "Business",
           "Business2", "Email", "Other", "BusinessFax", "Department", "Pager"]
# Feldnamen der Zuordnung (API-Namen) -> CSV-Spalte. "Mobile2" ist in der API das Mobiltelefon,
# im CSV heißt die Haupt-Mobilnummer "Mobile".
API_TO_CSV = {"CompanyName": "Company", "Mobile2": "Mobile"}
MAX_COMPANY = 50       # laut 3CX-Forum lehnt der Import längere Firmennamen ab
PART_SIZE = 500        # Standard; laut 3CX-Forum kann der Import bei sehr großen Dateien hängen bleiben
FILE_NAME = "3cx-telefonbuch.csv"


def export_dir() -> Path:
    path = settings.data_dir / "export"
    path.mkdir(parents=True, exist_ok=True)
    return path


def to_row(data: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """Wandelt einen Kontakt (Feldnamen der Zuordnung) in eine CSV-Zeile. Liefert (zeile, hinweise)."""
    row = {c: "" for c in COLUMNS}
    notes: list[str] = []
    for field, value in data.items():
        if not value:
            continue
        col = API_TO_CSV.get(field, field)
        if col == "Mobile" and row["Mobile"]:
            col = "Mobile2"  # zweite Mobilnummer
        if col not in row:
            notes.append(t("Field “{field}” does not exist in the 3CX import – ignored", field=field))
            continue
        if row[col]:
            notes.append(t("Column “{col}” mapped more than once – first value kept", col=col))
            continue
        row[col] = value
    if len(row["Company"]) > MAX_COMPANY:
        # kein Problem, nur Information – wird in write_export() gezählt und als INFO protokolliert
        row["Company"] = row["Company"][:MAX_COMPANY].rstrip()
    return row, notes


def render_csv(rows: list[dict[str, str]]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=COLUMNS, lineterminator="\r\n", quoting=csv.QUOTE_MINIMAL)
    writer.writeheader()
    for r in rows:
        # Zeilenumbrüche würden den 3CX-Import stören
        writer.writerow({k: " ".join(v.split()) for k, v in r.items()})
    return buf.getvalue().encode("utf-8")


def write_export(contacts: list[dict[str, str]], part_size: int | None = PART_SIZE) -> dict[str, Any]:
    """Schreibt die Gesamtdatei und – wenn part_size gesetzt ist und überschritten wird – zusätzlich
    Teildateien mit je part_size Kontakten."""
    rows, notes = [], set()
    truncated: list[str] = []  # Firmennamen, die für 3CX gekürzt wurden (nur Information)
    for c in sorted(contacts, key=lambda d: (d.get("CompanyName", "").lower(), d.get("LastName", "").lower(),
                                              d.get("FirstName", "").lower())):
        row, n = to_row(c)
        rows.append(row)
        company = (c.get("CompanyName") or "").strip()
        if len(company) > MAX_COMPANY and company not in truncated:
            truncated.append(company)
        notes.update(n)
    out = export_dir()
    for old in out.glob("3cx-telefonbuch*.csv"):
        old.unlink()
    (out / FILE_NAME).write_bytes(render_csv(rows))
    parts = []
    if part_size and len(rows) > part_size:
        for i in range(0, len(rows), part_size):
            name = f"3cx-telefonbuch-teil{i // part_size + 1}.csv"
            (out / name).write_bytes(render_csv(rows[i:i + part_size]))
            parts.append(name)
    info = {"created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "count": len(rows), "parts": parts, "part_size": part_size if parts else None,
            "notes": sorted(notes), "truncated": truncated, "max_company": MAX_COMPANY}
    (out / "export.json").write_text(json.dumps(info, ensure_ascii=False), encoding="utf-8")
    return info


def export_info() -> dict[str, Any] | None:
    path = export_dir() / "export.json"
    if not path.exists() or not (export_dir() / FILE_NAME).exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return None


def export_file(name: str) -> Path | None:
    """Nur bekannte Dateinamen ausliefern (kein Pfad-Traversal)."""
    info = export_info()
    if not info or name not in [FILE_NAME, *info.get("parts", [])]:
        return None
    path = export_dir() / name
    return path if path.exists() else None
