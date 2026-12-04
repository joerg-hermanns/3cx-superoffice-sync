"""Synchronisationslogik SuperOffice -> 3CX."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from datetime import datetime
from typing import Any

from . import db
from .config import update_secret
from .export3cx import PART_SIZE, write_export
from .importfile import ImportError_, current_file, read_rows
from .settings import settings
from .superoffice import SuperOfficeClient, get_column
from .threecx import ThreeCXClient, ThreeCXError

THREECX_FIELDS = [
    "FirstName", "LastName", "CompanyName", "Title", "Department", "Email",
    "Business", "Business2", "Mobile2", "Home", "Home2", "BusinessFax", "Other", "Pager",
]
PHONE_FIELDS = {"Business", "Business2", "Mobile2", "Home", "Home2", "BusinessFax", "Other", "Pager"}
NAME_FIELDS = ("FirstName", "LastName", "CompanyName")
MAX_LOG_LINES = 5000

_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")


def normalize_phone(value: str) -> str:
    value = value.replace("(0)", "").strip()
    if not value:
        return ""
    plus = value.startswith("+")
    digits = re.sub(r"\D", "", value)
    return ("+" if plus else "") + digits if digits else ""


EMAIL_FIELDS = {"Email"}
_NOT_IN_ADDR = r"\s<>@,;:\"'()\[\]"
_EMAIL = re.compile(rf"[^{_NOT_IN_ADDR}]+@[^{_NOT_IN_ADDR}]+\.[^{_NOT_IN_ADDR}.]+")


def normalize_email(value: str) -> str:
    """Bereinigt E-Mail-Angaben:
    'Max Muster <max@firma.de>' -> 'max@firma.de', 'mailto:max@firma.de' -> 'max@firma.de',
    'a@x.de; b@y.de' -> 'a@x.de' (erste Adresse). Ohne erkennbare Adresse -> ''."""
    text = (value or "").strip()
    if not text:
        return ""
    bracket = re.search(r"<([^<>]*@[^<>]*)>", text)
    if bracket:
        text = bracket.group(1)
    text = re.sub(r"mailto:", "", text, flags=re.I)
    found = _EMAIL.search(text)
    return found.group(0) if found else ""


def render(template: str, row: dict[str, Any]) -> str:
    text = _PLACEHOLDER.sub(lambda m: get_column(row, m.group(1).strip()), template)
    return re.sub(r"\s+", " ", text).strip()


def build_contact(row: dict[str, Any], mapping: list[dict[str, str]], normalize: bool,
                  normalize_emails: bool = True) -> dict[str, str]:
    data: dict[str, str] = {}
    for m in mapping:
        field = (m.get("field") or "").strip()
        if not field:
            continue
        value = render(m.get("template", ""), row)
        if normalize and field in PHONE_FIELDS:
            value = normalize_phone(value)
        elif normalize_emails and field in EMAIL_FIELDS:
            value = normalize_email(value)
        data[field] = value
    return data


def contact_hash(data: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def display_name(data: dict[str, str]) -> str:
    name = " ".join(x for x in (data.get("FirstName", ""), data.get("LastName", "")) if x)
    company = data.get("CompanyName", "")
    if name and company:
        return f"{name} ({company})"
    return name or company or "?"


class RunLogger:
    def __init__(self, run_id: int):
        self.run_id = run_id
        self.lines: list[str] = []
        self.stats: dict[str, int] = {k: 0 for k in db.STAT_FIELDS}
        self._last_flush = 0.0

    def _add(self, level: str, msg: str) -> None:
        stamp = datetime.now(settings.tz).strftime("%H:%M:%S")
        if len(self.lines) < MAX_LOG_LINES:
            self.lines.append(f"{stamp} {level:<5} {msg}")
        elif len(self.lines) == MAX_LOG_LINES:
            self.lines.append(f"{stamp} WARN  Log gekürzt – weitere Einträge werden verworfen")
        if time.time() - self._last_flush > 2:
            self.flush()

    def info(self, msg: str) -> None:
        self._add("INFO", msg)

    def warn(self, msg: str) -> None:
        self._add("WARN", msg)

    def error(self, msg: str) -> None:
        self._add("ERROR", msg)

    def text(self) -> str:
        return "\n".join(self.lines)

    def flush(self) -> None:
        self._last_flush = time.time()
        db.update_run_log(self.run_id, self.text(), self.stats)


def composite_key(data: dict[str, str]) -> str:
    """Schlüssel für Dateien ohne ID-Spalte: Vorname|Nachname|Firma|E-Mail."""
    parts = [data.get(f, "").strip().lower() for f in ("FirstName", "LastName", "CompanyName", "Email")]
    return "name:" + "|".join(parts) if any(parts) else ""


async def load_source(cfg: dict[str, Any], log: RunLogger | None = None,
                      max_rows: int | None = None) -> tuple[list[dict[str, Any]], str, str]:
    """Liest die Quelldaten. Liefert (zeilen, schlüsselspalte, beschreibung);
    schlüsselspalte "" bedeutet: zusammengesetzter Schlüssel."""
    so_cfg = cfg["superoffice"]
    mode = so_cfg.get("source_mode")
    if mode == "file":
        path = current_file()
        if not path:
            raise ImportError_("Es wurde noch keine Importdatei hochgeladen")
        _, rows = await asyncio.to_thread(read_rows, path)
        desc = f"Importdatei „{cfg['file'].get('filename') or path.name}“"
        return rows[:max_rows] if max_rows else rows, (cfg["file"].get("key_column") or "").strip(), desc
    so = SuperOfficeClient(
        so_cfg, on_new_refresh_token=lambda t: update_secret("superoffice", "refresh_token", t)
    )
    desc = (f"SuperOffice-Selektion {so_cfg.get('selection_id')}" if mode == "selection"
            else f"SuperOffice-Archiv {so_cfg.get('archive_provider')}")
    if log:
        log.info(f"Lese Daten aus {desc} …")
    rows = await so.fetch_rows(max_rows=max_rows)
    return rows, (so_cfg.get("key_column") or "personId").strip(), desc


async def run_sync(cfg: dict[str, Any], log: RunLogger, dry_run: bool = False) -> tuple[str, str]:
    """Führt eine Synchronisation aus. Liefert (status, meldung)."""
    s = log.stats
    sync_cfg = cfg["sync"]
    mapping = [m for m in cfg.get("mapping", []) if (m.get("field") or "").strip()]
    if not mapping:
        raise ValueError("Keine Feldzuordnung konfiguriert")
    prefix = "[Testlauf] " if dry_run else ""
    if dry_run:
        log.info("Testlauf: es werden keine Änderungen in 3CX vorgenommen")

    # 1. Quelle lesen
    rows, key_col, desc = await load_source(cfg, log)
    s["source_count"] = len(rows)
    log.info(f"{len(rows)} Datensätze gelesen ({desc})")
    if not key_col:
        log.info("Keine Schlüsselspalte – Kontakte werden über Vorname/Nachname/Firma/E-Mail erkannt")

    # 2. Zielkontakte aufbauen
    contacts: dict[str, dict[str, str]] = {}
    for row in rows:
        data = build_contact(row, mapping, bool(sync_cfg.get("normalize_numbers", True)),
                             bool(sync_cfg.get("normalize_emails", True)))
        key = get_column(row, key_col) if key_col else composite_key(data)
        if not key:
            s["skipped"] += 1
            log.warn(f"Datensatz ohne Schlüssel '{key_col}' übersprungen")
            continue
        if not any(data.get(f) for f in NAME_FIELDS):
            s["skipped"] += 1
            log.warn(f"{key}: weder Name noch Firma – übersprungen")
            continue
        if sync_cfg.get("skip_without_number", True) and not any(data.get(f) for f in PHONE_FIELDS):
            s["skipped"] += 1
            continue
        if key in contacts:
            log.warn(f"{key}: doppelt in der Quelle – letzter Eintrag gewinnt")
        contacts[key] = data
    log.info(f"{len(contacts)} Kontakte zu synchronisieren, {s['skipped']} übersprungen")

    # 3a. Ziel: CSV-Datei für den manuellen Import in 3CX
    if sync_cfg.get("target", "api") == "csv":
        if dry_run:
            log.info(f"[Testlauf] Es würde eine 3CX-Importdatei mit {len(contacts)} Kontakten erzeugt")
            return "success", f"[Testlauf] Importdatei mit {len(contacts)} Kontakten"
        part_size = int(sync_cfg.get("csv_part_size") or PART_SIZE) if sync_cfg.get("csv_split", True) else None
        info = await asyncio.to_thread(write_export, list(contacts.values()), part_size)
        s["created"] = info["count"]
        for note in info["notes"]:
            log.warn(note)
        msg = f"3CX-Importdatei erzeugt: {info['count']} Kontakte"
        if info["parts"]:
            msg += f" (zusätzlich in {len(info['parts'])} Teildateien à {part_size})"
        log.info(msg)
        return ("warning" if info["notes"] else "success"), msg

    # 3. Abgleich mit 3CX
    mapped = db.get_mappings()
    async with ThreeCXClient(cfg["threecx"]) as tcx:
        existing = await tcx.list_contact_ids()
        log.info(f"3CX: {len(existing)} Kontakte im Firmen-Telefonbuch, {len(mapped)} davon von dieser App verwaltet")

        for key, data in contacts.items():
            h = contact_hash(data)
            m = mapped.get(key)
            name = display_name(data)
            try:
                if m and m["tcx_id"] in existing:
                    if m["hash"] == h:
                        s["unchanged"] += 1
                        continue
                    if not dry_run:
                        ok = await tcx.update_contact(m["tcx_id"], data)
                        if not ok:  # zwischenzeitlich in 3CX gelöscht
                            new_id = await tcx.create_contact({k: v for k, v in data.items() if v})
                            db.upsert_mapping(key, new_id, h, name)
                            s["created"] += 1
                            log.info(f"Neu angelegt (war in 3CX gelöscht): {name}")
                            continue
                        db.upsert_mapping(key, m["tcx_id"], h, name)
                    s["updated"] += 1
                    log.info(f"{prefix}Aktualisiert: {name}")
                else:
                    if not dry_run:
                        new_id = await tcx.create_contact({k: v for k, v in data.items() if v})
                        db.upsert_mapping(key, new_id, h, name)
                    s["created"] += 1
                    log.info(f"{prefix}Neu angelegt: {name}")
            except ThreeCXError as exc:
                s["errors"] += 1
                log.error(f"{name}: {exc}")

        # 4. Entfernte Kontakte löschen
        removed = [k for k in mapped if k not in contacts]
        status, message = "success", ""
        if removed and not sync_cfg.get("delete_removed", True):
            log.info(f"{len(removed)} Kontakte nicht mehr in der Quelle – Löschen ist deaktiviert")
        elif removed:
            limit = int(sync_cfg.get("max_delete_percent", 30))
            pct = len(removed) * 100 / max(1, len(mapped))
            if len(mapped) >= 10 and pct > limit:
                status = "warning"
                message = (f"Löschen übersprungen: {len(removed)} von {len(mapped)} Kontakten "
                           f"({pct:.0f} %) würden gelöscht, Grenze {limit} %")
                log.warn(message)
            else:
                for key in removed:
                    tcx_id = mapped[key]["tcx_id"]
                    try:
                        if not dry_run:
                            if tcx_id in existing:
                                await tcx.delete_contact(tcx_id)
                            db.delete_mapping(key)
                        s["deleted"] += 1
                        log.info(f"{prefix}Gelöscht: SuperOffice-Schlüssel {key} (3CX-Id {tcx_id})")
                    except ThreeCXError as exc:
                        s["errors"] += 1
                        log.error(f"Löschen {key}: {exc}")

    if s["errors"]:
        status = "warning"
        message = message or f"{s['errors']} Fehler bei der Übertragung"
    summary = (f"{prefix}Neu {s['created']}, geändert {s['updated']}, gelöscht {s['deleted']}, "
               f"unverändert {s['unchanged']}, übersprungen {s['skipped']}, Fehler {s['errors']}")
    log.info(summary)
    return status, message or summary


async def run_purge(cfg: dict[str, Any], log: RunLogger) -> tuple[str, str]:
    """Löscht alle von dieser App angelegten Kontakte aus 3CX und leert die Zuordnungstabelle."""
    s = log.stats
    mapped = db.get_mappings()
    log.info(f"Bereinigung: {len(mapped)} von dieser App verwaltete Kontakte werden aus 3CX entfernt")
    async with ThreeCXClient(cfg["threecx"]) as tcx:
        existing = await tcx.list_contact_ids()
        for key, m in mapped.items():
            try:
                if m["tcx_id"] in existing:
                    await tcx.delete_contact(m["tcx_id"])
                db.delete_mapping(key)
                s["deleted"] += 1
            except ThreeCXError as exc:
                s["errors"] += 1
                log.error(f"Löschen {key}: {exc}")
    msg = f"Bereinigung: {s['deleted']} Kontakte entfernt, Fehler {s['errors']}"
    log.info(msg)
    return ("warning" if s["errors"] else "success"), msg
