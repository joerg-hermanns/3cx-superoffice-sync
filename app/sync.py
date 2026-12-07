"""Synchronisationslogik SuperOffice -> 3CX."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any

from . import db
from .config import active_mapping, update_secret
from .i18n import t
from .exchange import ExchangeClient, ExchangeError, graph_hash, to_graph, with_marker
from .export3cx import PART_SIZE, write_export
from .importfile import ImportError_, current_file, read_rows
from .settings import settings
from .superoffice import SuperOfficeClient, SuperOfficeError, get_column
from .threecx import ThreeCXClient, ThreeCXError

THREECX_FIELDS = [
    "FirstName", "LastName", "CompanyName", "Title", "Department", "Email",
    "Business", "Business2", "Mobile2", "Home", "Home2", "BusinessFax", "Other", "Pager",
]
# Nur für Exchange (3CX kennt keine Adressfelder): geschäftliche Adresse des Kontakts
ADDRESS_FIELDS = ["BusinessStreet", "BusinessStreet2", "BusinessPostalCode", "BusinessCity", "BusinessState",
                  "BusinessCountry"]
MAPPING_FIELDS = THREECX_FIELDS + ADDRESS_FIELDS  # Auswahl in der Feldzuordnung
PHONE_FIELDS = {"Business", "Business2", "Mobile2", "Home", "Home2", "BusinessFax", "Other", "Pager"}
NAME_FIELDS = ("FirstName", "LastName", "CompanyName")
MAX_LOG_LINES = 5000

_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")


_PHONE_SPLIT = re.compile(r"[;,|\n]|\b(?:oder|or|bzw)\b", re.I)  # mehrere Nummern in einem Feld
_TRUNK_ZERO = re.compile(r"\(\s*0\s*\)")  # „+49 (0)211“ – die (0) entfällt bei internationaler Schreibweise
_NOT_PHONE = re.compile(r"[^\d+\s\-/().]")  # alles außer Ziffern, + und üblichen Trennzeichen


def clean_phone(value: str, compact: bool = True) -> str:
    """Bereinigt eine Rufnummer – wird immer angewendet:
    - ungültige Zeichen (Buchstaben, „Tel.:“, „Durchwahl“ …) werden entfernt,
    - internationale Vorwahl „00“ wird zu „+“ (0049 211 … -> +49 211 …), „(0)“ entfällt,
    - stehen mehrere Nummern im Feld (getrennt durch ; , | „oder“), wird die erste verwendet.
    compact=True (Option „Rufnummern kompakt schreiben“): nur Ziffern und führendes +, z. B. +4921112345."""
    text = _PHONE_SPLIT.split(value or "", maxsplit=1)[0]
    text = _NOT_PHONE.sub(" ", _TRUNK_ZERO.sub(" ", text)).strip()
    plus = text.startswith("+")
    body = (text[1:] if plus else text).replace("+", " ")
    digits = re.sub(r"\D", "", body)
    if not plus and digits.startswith("00"):
        plus, digits = True, digits[2:]
        body = re.sub(r"^\D*0\D*0", "", body)
    if not digits:
        return ""
    if compact:
        return ("+" if plus else "") + digits
    body = re.sub(r"\(\s*\)", " ", body)
    body = re.sub(r"\s+", " ", body).strip(" -/.")
    return ("+" if plus else "") + body


def normalize_phone(value: str) -> str:
    return clean_phone(value, compact=True)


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
        if field in PHONE_FIELDS:
            value = clean_phone(value, compact=normalize)
        elif normalize_emails and field in EMAIL_FIELDS:
            value = normalize_email(value)
        data[field] = value
    return data


def threecx_data(data: dict[str, str]) -> dict[str, str]:
    """Nur die Felder, die 3CX kennt (Adressfelder gehen nur an Exchange)."""
    return {k: v for k, v in data.items() if k in THREECX_FIELDS}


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
            self.lines.append(f"{stamp} WARN  " + t("Log truncated – further entries are discarded"))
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


MAX_DETAIL_LINES = 200


def _detail(log: RunLogger, n: int, msg: str) -> None:
    """Einzelne Änderungen protokollieren – bei sehr vielen nur die ersten."""
    if n <= MAX_DETAIL_LINES:
        log.info(msg)
    elif n == MAX_DETAIL_LINES + 1:
        log.info(t("… further individual messages are not logged (more than {n})", n=MAX_DETAIL_LINES))


def composite_key(data: dict[str, str]) -> str:
    """Schlüssel für Dateien ohne ID-Spalte: Vorname|Nachname|Firma|E-Mail."""
    parts = [data.get(f, "").strip().lower() for f in ("FirstName", "LastName", "CompanyName", "Email")]
    return "name:" + "|".join(parts) if any(parts) else ""


def source_fingerprint(so_cfg: dict[str, Any]) -> str:
    """Ändert sich, sobald sich die Abfrage ändert – dann ist der gespeicherte Datenstand ungültig."""
    relevant = {k: so_cfg.get(k) for k in (
        "environment", "tenant", "webapi_url", "source_mode", "selection_id", "archive_provider",
        "archive_filter", "columns", "key_column", "updated_columns")}
    return hashlib.sha256(json.dumps(relevant, sort_keys=True).encode()).hexdigest()[:16]


def _parse_utc(value: str) -> datetime | None:
    try:
        dt = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class _NeedFull(Exception):
    pass


async def _fetch_changes(so: SuperOfficeClient, so_cfg: dict[str, Any], key_col: str,
                         since: datetime, log: RunLogger | None) -> list[dict[str, Any]]:
    """Änderungsabruf: nur die Schlüssel aller Mitglieder (für Zu- und Abgänge) plus die vollständigen
    Datensätze, deren Person oder Firma seit dem letzten Abruf geändert wurde."""
    cols = [c.strip() for c in so_cfg.get("updated_columns") or [] if c.strip()]
    if not cols or any(not re.fullmatch(r"[A-Za-z0-9_/.]+", c) for c in cols):
        raise _NeedFull(t("no valid modification-date columns configured"))
    snapshot = db.get_source_rows()
    # Die Änderungszeitpunkte haben keine Zeitzone, und "after" arbeitet bei diesen Spalten (Typ date) laut
    # SuperOffice-Doku tageweise -> mit Puffer ab dem Vortag des letzten Abrufs laden (lieber etwas mehr)
    day = (since.astimezone(settings.tz).date() - timedelta(days=1)).isoformat()
    condition = " or ".join(f"{c} after '{day}'" for c in cols)

    key_rows = await so.fetch_rows(columns=[key_col])
    keys = list(dict.fromkeys(k for k in (get_column(r, key_col) for r in key_rows) if k))
    data_cols = [c.strip() for c in so_cfg.get("columns", []) if c.strip()]
    # Änderungsdatum mitlesen, um prüfen zu können, ob SuperOffice den Filter wirklich angewendet hat
    loaded = await so.fetch_rows(columns=data_cols + [c for c in cols if c not in data_cols],
                                 extra_filter=condition)
    changed = {get_column(r, key_col): r for r in loaded}
    changed.pop("", None)

    missing = [k for k in keys if k not in snapshot and k not in changed]
    if missing:
        raise _NeedFull(t("{n} new members without changes since {day}", n=len(missing), day=day))

    # Inhaltlicher Vergleich mit dem gespeicherten Stand: wegen des Puffers beim Filter kommen
    # auch Datensätze zurück, die schon beim letzten Lauf übernommen wurden
    compare = list(dict.fromkeys([key_col] + data_cols))
    differs = lambda a, b: any(get_column(a, c) != get_column(b, c) for c in compare)  # noqa: E731
    members = set(keys)
    new = [k for k in keys if k not in snapshot]
    upd = [k for k in keys if k in snapshot and k in changed and differs(changed[k], snapshot[k])]
    removed = len(set(snapshot) - members)
    if log:
        cutoff = date.fromisoformat(day)
        stale = sum(1 for r in loaded if _not_changed_since(r, cols, cutoff))
        if stale and len(loaded) >= len(keys):
            # Filter komplett ignoriert (alle Mitglieder zurückgeliefert): ab jetzt direkt Vollabruf,
            # bis sich die Abfrage ändert (neuer Fingerabdruck) – spart den zusätzlichen Schlüssel-Abruf
            db.set_state(change_filter_ignored=source_fingerprint(so_cfg))
            log.warn(t("SuperOffice ignores the change filter for this source ({stale} of {total} returned records were last modified before {day}). The sync is still correct; from now on every run loads all records directly. Changing the modification-date columns makes the app try the filter again.",
                       stale=stale, total=len(loaded), day=day))
        elif stale:
            log.warn(t("SuperOffice did not (fully) apply the change filter: {stale} of {total} returned records were last modified before {day}. The sync is still correct but saves no data.",
                       stale=stale, total=len(loaded), day=day))
        log.info(t("Incremental fetch: {members} members – {new} new, {changed} changed, {removed} no longer included ({loaded} records modified after {day} loaded, the rest from the stored snapshot)",
                   members=len(keys), new=len(new), changed=len(upd), removed=removed, loaded=len(loaded),
                   day=day))
        for k in upd[:MAX_DETAIL_LINES]:
            log.info(t("Changed in SuperOffice: {column} {key}", column=key_col, key=k))
    return [changed.get(k) or snapshot[k] for k in keys]


def _to_date(value: str) -> date | None:
    """Datumswerte von SuperOffice: ISO (2024-05-03T…), invariant (05/03/2024 …) oder deutsch (03.05.2024)."""
    v = (value or "").strip()
    try:
        if m := re.match(r"(\d{4})-(\d{1,2})-(\d{1,2})", v):
            return date(int(m[1]), int(m[2]), int(m[3]))
        if m := re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", v):
            return date(int(m[3]), int(m[1]), int(m[2]))
        if m := re.match(r"(\d{1,2})\.(\d{1,2})\.(\d{4})", v):
            return date(int(m[3]), int(m[2]), int(m[1]))
    except ValueError:
        return None
    return None


def _not_changed_since(row: dict[str, Any], cols: list[str], cutoff: date) -> bool:
    """True, wenn alle Änderungsdaten lesbar und nicht nach dem Stichtag sind (Filter offenbar ignoriert)."""
    dates = [_to_date(get_column(row, c)) for c in cols]
    if any(d is None and get_column(row, c) for d, c in zip(dates, cols)):
        return False  # unbekanntes Format -> nicht beurteilen
    return all(d is None or d <= cutoff for d in dates)


async def load_source(cfg: dict[str, Any], log: RunLogger | None = None,
                      max_rows: int | None = None, full: bool = False,
                      persist: bool = False) -> tuple[list[dict[str, Any]], str, str]:
    """Liest die Quelldaten. Liefert (zeilen, schlüsselspalte, beschreibung);
    schlüsselspalte "" bedeutet: zusammengesetzter Schlüssel.

    Bei SuperOffice wird – sofern aktiviert und ein gültiger gespeicherter Stand vorliegt – nur ein
    Änderungsabruf gemacht; sonst (oder mit full=True) wird alles geladen. persist=True speichert den
    neuen Stand für den nächsten Änderungsabruf."""
    so_cfg = cfg["superoffice"]
    sync_cfg = cfg["sync"]
    mode = so_cfg.get("source_mode")
    if mode == "file":
        path = current_file()
        if not path:
            raise ImportError_(t("No import file has been uploaded yet"))
        _, rows = await asyncio.to_thread(read_rows, path)
        desc = t("import file “{name}”", name=cfg['file'].get('filename') or path.name)
        return rows[:max_rows] if max_rows else rows, (cfg["file"].get("key_column") or "").strip(), desc
    so = SuperOfficeClient(
        so_cfg, on_new_refresh_token=lambda tok: update_secret("superoffice", "refresh_token", tok)
    )
    key_col = (so_cfg.get("key_column") or "personId").strip()
    desc = (t("SuperOffice selection {id}", id=so_cfg.get('selection_id')) if mode == "selection"
            else t("SuperOffice archive {provider}", provider=so_cfg.get('archive_provider')))
    if max_rows:  # Verbindungstest
        return await so.fetch_rows(max_rows=max_rows), key_col, desc

    started = datetime.now(timezone.utc)
    fingerprint = source_fingerprint(so_cfg)
    last_full = _parse_utc(db.get_state("last_full_at"))
    last_source = _parse_utc(db.get_state("last_source_at"))
    max_age = timedelta(hours=max(1, int(sync_cfg.get("full_sync_hours") or 24)))
    reason = ""
    if full:
        reason = t("requested manually")
    elif not sync_cfg.get("incremental", True):
        reason = t("incremental fetch is disabled")
    elif db.get_state("source_fingerprint") != fingerprint or not last_full or not last_source:
        reason = t("no valid stored snapshot yet")
    elif db.get_state("change_filter_ignored") == fingerprint:
        reason = t("SuperOffice ignores the change filter for this source")
    elif started - last_full >= max_age:
        reason = t("last full fetch older than {hours:.0f} h", hours=max_age.total_seconds() / 3600)

    if not reason:
        if log:
            log.info(t("Reading changes from {desc} …", desc=desc))
        try:
            rows = await _fetch_changes(so, so_cfg, key_col, last_source, log)
            if persist:
                db.replace_source_rows(_by_key(rows, key_col), last_source_at=started.isoformat())
            return rows, key_col, t("{desc} (incremental fetch)", desc=desc)
        except _NeedFull as exc:
            reason = str(exc)
        except SuperOfficeError as exc:
            reason = t("Incremental fetch failed: {exc}", exc=exc)
            if log:
                log.warn(reason)

    if log:
        log.info(t("Reading all data from {desc} (full fetch: {reason}) …", desc=desc, reason=reason))
    rows = await so.fetch_rows()
    if persist:
        db.replace_source_rows(_by_key(rows, key_col), source_fingerprint=fingerprint,
                               last_full_at=started.isoformat(), last_source_at=started.isoformat())
    return rows, key_col, desc


def _by_key(rows: list[dict[str, Any]], key_col: str) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        k = get_column(r, key_col)
        if k:
            out[k] = r
    return out


async def run_sync(cfg: dict[str, Any], log: RunLogger, dry_run: bool = False,
                   full: bool = False) -> tuple[str, str]:
    """Führt eine Synchronisation aus. Liefert (status, meldung)."""
    s = log.stats
    sync_cfg = cfg["sync"]
    mapping = [m for m in active_mapping(cfg) if (m.get("field") or "").strip()]
    if not mapping:
        raise ValueError(t("No field mapping configured"))
    prefix = t("[Dry run] ") if dry_run else ""
    if dry_run:
        log.info(t("Dry run: no changes will be made in 3CX and Exchange")
                 if cfg.get("exchange", {}).get("enabled")
                 else t("Dry run: no changes will be made in 3CX"))

    # 1. Quelle lesen
    rows, key_col, desc = await load_source(cfg, log, full=full, persist=not dry_run)
    s["source_count"] = len(rows)
    log.info(t("{n} records read ({desc})", n=len(rows), desc=desc))
    if not key_col:
        log.info(t("No key column – contacts are matched by first name/last name/company/email"))

    # 2. Zielkontakte aufbauen
    contacts: dict[str, dict[str, str]] = {}
    for row in rows:
        data = build_contact(row, mapping, bool(sync_cfg.get("normalize_numbers", True)),
                             bool(sync_cfg.get("normalize_emails", True)))
        key = get_column(row, key_col) if key_col else composite_key(data)
        if not key:
            s["skipped"] += 1
            log.warn(t("Record without key '{column}' skipped", column=key_col))
            continue
        if not any(data.get(f) for f in NAME_FIELDS):
            s["skipped"] += 1
            cols = list(dict.fromkeys(c for m in mapping if m.get("field") in NAME_FIELDS
                                      for c in re.findall(r"\{([^{}]+)\}", m.get("template", ""))))
            log.warn(t("{key}: neither name nor company – skipped (empty in the source: {columns})",
                       key=key, columns=", ".join(cols)) if cols
                     else t("{key}: neither name nor company – skipped", key=key))
            continue
        if sync_cfg.get("skip_without_number", True) and not any(data.get(f) for f in PHONE_FIELDS):
            s["skipped"] += 1
            raw = [f"{m['field']}=„{v}“" for m in mapping if m.get("field") in PHONE_FIELDS
                   and (v := render(m.get("template", ""), row))]
            _detail(log, s["skipped"],
                    t("Skipped (no valid phone number): {name} – source: {source}",
                      name=display_name(data), source=", ".join(raw)) if raw
                    else t("Skipped (no valid phone number): {name}", name=display_name(data)))
            continue
        if key in contacts:
            log.warn(t("{key}: duplicate in source – last entry wins", key=key))
        contacts[key] = data
    log.info(t("{n} contacts to sync, {skipped} skipped", n=len(contacts), skipped=s['skipped']))

    status, message = await _sync_threecx(cfg, log, contacts, dry_run, prefix)
    if cfg.get("exchange", {}).get("enabled"):
        ex_status, ex_message = await sync_exchange(cfg, log, contacts, dry_run)
        status = max(status, ex_status, key=_STATUS_ORDER.index)
        message = f"{message} · {ex_message}"
    return status, message


_STATUS_ORDER = ["success", "warning", "error"]


async def _sync_threecx(cfg: dict[str, Any], log: RunLogger, contacts: dict[str, dict[str, str]],
                        dry_run: bool, prefix: str) -> tuple[str, str]:
    """Ziel 3CX: Importdatei erzeugen oder direkt per API abgleichen."""
    s = log.stats
    contacts = {k: threecx_data(d) for k, d in contacts.items()}
    sync_cfg = cfg["sync"]

    # 3a. Ziel: CSV-Datei für den manuellen Import in 3CX
    if sync_cfg.get("target", "api") == "csv":
        # Vergleich mit der zuletzt erzeugten Datei -> echte Zahlen für neu/geändert/entfernt/unverändert
        hashes = {k: contact_hash(d) for k, d in contacts.items()}
        have_base = db.get_state("export_hashes") == "1"
        prev = db.get_export_hashes()
        if have_base:
            for k, h in hashes.items():
                if k not in prev:
                    s["created"] += 1
                    _detail(log, s["created"], prefix + t("New: {name}", name=display_name(contacts[k])))
                elif prev[k] != h:
                    s["updated"] += 1
                    _detail(log, s["updated"], prefix + t("Changed: {name}", name=display_name(contacts[k])))
                else:
                    s["unchanged"] += 1
            s["deleted"] = sum(1 for k in prev if k not in hashes)
        diff = (t("new {created}, changed {updated}, removed {deleted}, unchanged {unchanged}",
                  created=s['created'], updated=s['updated'], deleted=s['deleted'], unchanged=s['unchanged'])
                if have_base else t("baseline saved for comparison with later runs"))
        if dry_run:
            log.info(prefix + t("A 3CX import file with {n} contacts would be created ({diff})",
                                n=len(contacts), diff=diff))
            return "success", prefix + t("Import file with {n} contacts ({diff})", n=len(contacts), diff=diff)
        part_size = int(sync_cfg.get("csv_part_size") or PART_SIZE) if sync_cfg.get("csv_split", True) else None
        info = await asyncio.to_thread(write_export, list(contacts.values()), part_size)
        db.replace_export_hashes(hashes)
        for note in info["notes"]:
            log.warn(note)
        if info.get("truncated"):
            log.info(t("Company name truncated to {n} characters for 3CX: {count} companies",
                       n=info["max_company"], count=len(info["truncated"])))
            for i, name in enumerate(info["truncated"], 1):
                _detail(log, i, t("Truncated: {name}", name=name))
        msg = t("3CX import file created: {n} contacts ({diff})", n=info['count'], diff=diff)
        if info["parts"]:
            msg += t(", additionally in {parts} part files of {size} each", parts=len(info['parts']), size=part_size)
        log.info(msg)
        return ("warning" if info["notes"] else "success"), msg

    # 3. Abgleich mit 3CX
    mapped = db.get_mappings()
    async with ThreeCXClient(cfg["threecx"]) as tcx:
        existing = await tcx.list_contact_ids()
        log.info(t("3CX: {n} contacts in the company phonebook, {managed} of them managed by this app",
                   n=len(existing), managed=len(mapped)))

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
                            log.info(t("Created (had been deleted in 3CX): {name}", name=name))
                            continue
                        db.upsert_mapping(key, m["tcx_id"], h, name)
                    s["updated"] += 1
                    log.info(prefix + t("Updated: {name}", name=name))
                else:
                    if not dry_run:
                        new_id = await tcx.create_contact({k: v for k, v in data.items() if v})
                        db.upsert_mapping(key, new_id, h, name)
                    s["created"] += 1
                    log.info(prefix + t("Created: {name}", name=name))
            except ThreeCXError as exc:
                s["errors"] += 1
                log.error(f"{name}: {exc}")

        # 4. Entfernte Kontakte löschen
        removed = [k for k in mapped if k not in contacts]
        status, message = "success", ""
        if removed and not sync_cfg.get("delete_removed", True):
            log.info(t("{n} contacts no longer in the source – deletion is disabled", n=len(removed)))
        elif removed:
            limit = int(sync_cfg.get("max_delete_percent", 30))
            pct = len(removed) * 100 / max(1, len(mapped))
            if len(mapped) >= 10 and pct > limit:
                status = "warning"
                message = t("Deletion skipped: {n} of {total} contacts ({pct:.0f} %) would be deleted, limit {limit} %",
                            n=len(removed), total=len(mapped), pct=pct, limit=limit)
                log.warn(message)
                log.info(t("The limit can be changed under Configuration → Sync → Deletion (100 = no limit)."))
            else:
                for key in removed:
                    tcx_id = mapped[key]["tcx_id"]
                    try:
                        if not dry_run:
                            if tcx_id in existing:
                                await tcx.delete_contact(tcx_id)
                            db.delete_mapping(key)
                        s["deleted"] += 1
                        log.info(prefix + t("Deleted: SuperOffice key {key} (3CX ID {id})", key=key, id=tcx_id))
                    except ThreeCXError as exc:
                        s["errors"] += 1
                        log.error(t("Delete {key}: {exc}", key=key, exc=exc))

    if s["errors"]:
        status = "warning"
        message = message or t("{n} errors during transfer", n=s['errors'])
    summary = prefix + t("New {created}, changed {updated}, deleted {deleted}, unchanged {unchanged}, skipped {skipped}, errors {errors}",
                         created=s['created'], updated=s['updated'], deleted=s['deleted'],
                         unchanged=s['unchanged'], skipped=s['skipped'], errors=s['errors'])
    log.info(summary)
    return status, message or summary


EXCHANGE_CHUNK = 200  # Aufträge je Block (Fortschrittsmeldung danach)


async def sync_exchange(cfg: dict[str, Any], log: RunLogger, contacts: dict[str, dict[str, str]],
                        dry_run: bool = False) -> tuple[str, str]:
    """Gleicht die Kontakte mit dem Kontaktordner der Shared-Mailbox ab. Liefert (status, kurzmeldung)."""
    ex_cfg, sync_cfg = cfg["exchange"], cfg["sync"]
    prefix = t("[Dry run] ") if dry_run else ""
    st = {"created": 0, "updated": 0, "deleted": 0, "unchanged": 0, "errors": 0}
    try:
        async with ExchangeClient(ex_cfg) as ex:
            where = ex.where
            found = await ex.ensure_folder(create=not dry_run)
            existing = await ex.list_contacts() if found else []
            if not found:
                log.info(prefix + t("Exchange: {where} does not exist yet and will be created on the first real run",
                                    where=where))
            managed: dict[str, dict[str, Any]] = {}
            dupes: list[dict[str, Any]] = []
            for item in existing:  # Kontakte ohne eigenen Schlüssel (von Hand angelegt) bleiben unberührt
                if not item["key"]:
                    continue
                if item["key"] in managed:
                    dupes.append(item)
                else:
                    managed[item["key"]] = item
            log.info(t("Exchange {mailbox}, {where}: {n} contacts, {managed} of them managed by this app",
                       mailbox=ex.mailbox, where=where, n=len(existing), managed=len(managed)))

            def job(kind: str, label: str, action) -> Any:
                async def run() -> None:
                    try:
                        if not dry_run:
                            await action()
                        st[kind] += 1
                        _detail(log, st[kind], f"{prefix}Exchange {label}")
                    except ExchangeError as exc:
                        st["errors"] += 1
                        if st["errors"] <= MAX_DETAIL_LINES:
                            log.error(f"Exchange {label}: {exc}")
                return run

            jobs = []
            for key, data in contacts.items():
                body = to_graph(data)
                h = graph_hash(body)
                item = managed.get(key)
                name = display_name(data)
                if item and item["hash"] == h:
                    st["unchanged"] += 1
                    continue
                full_body = with_marker(body, key, h)
                if item:
                    async def update(cid=item["id"], b=full_body) -> None:
                        if not await ex.update_contact(cid, b):  # zwischenzeitlich gelöscht
                            await ex.create_contact(b)
                    jobs.append(job("updated", t("updated: {name}", name=name), update))
                else:
                    jobs.append(job("created", t("new: {name}", name=name), lambda b=full_body: ex.create_contact(b)))

            removed = [managed[k] for k in managed if k not in contacts]
            message = ""
            if removed and not sync_cfg.get("delete_removed", True):
                log.info(t("Exchange: {n} contacts no longer in the source – deletion is disabled", n=len(removed)))
                removed = []
            elif removed:
                limit = int(sync_cfg.get("max_delete_percent", 30))
                pct = len(removed) * 100 / max(1, len(managed))
                if len(managed) >= 10 and pct > limit:
                    message = t("Exchange: deletion skipped – {n} of {total} contacts ({pct:.0f} %) would be deleted, limit {limit} %",
                                n=len(removed), total=len(managed), pct=pct, limit=limit)
                    log.warn(message)
                    log.info(t("The limit can be changed under Configuration → Sync → Deletion (100 = no limit)."))
                    removed = []
            for item, dup in [(r, False) for r in removed] + [(d, True) for d in dupes]:
                name = item['displayName'] or item['key']
                label = t("deleted: {name} (duplicate)", name=name) if dup else t("deleted: {name}", name=name)
                jobs.append(job("deleted", label, lambda cid=item["id"]: ex.delete_contact(cid)))

            for i in range(0, len(jobs), EXCHANGE_CHUNK):
                await asyncio.gather(*(j() for j in jobs[i:i + EXCHANGE_CHUNK]))
                if len(jobs) > EXCHANGE_CHUNK and i + EXCHANGE_CHUNK < len(jobs):
                    log.info(t("Exchange: {done} of {total} changes transferred …",
                               done=i + EXCHANGE_CHUNK, total=len(jobs)))
    except ExchangeError as exc:
        log.error(f"Exchange: {exc}")
        return "error", t("Exchange failed: {exc}", exc=exc)[:400]

    summary = prefix + t("Exchange: new {created}, changed {updated}, deleted {deleted}, unchanged {unchanged}, errors {errors}",
                         created=st['created'], updated=st['updated'], deleted=st['deleted'],
                         unchanged=st['unchanged'], errors=st['errors'])
    log.info(summary)
    status = "warning" if st["errors"] or message else "success"
    return status, message or summary


async def run_purge(cfg: dict[str, Any], log: RunLogger) -> tuple[str, str]:
    """Löscht alle von dieser App angelegten Kontakte aus 3CX und leert die Zuordnungstabelle."""
    s = log.stats
    mapped = db.get_mappings()
    log.info(t("Purge: {n} contacts managed by this app are being removed from 3CX", n=len(mapped)))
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
                log.error(t("Delete {key}: {exc}", key=key, exc=exc))
    msg = t("Purge: {n} contacts removed, errors {errors}", n=s['deleted'], errors=s['errors'])
    log.info(msg)
    return ("warning" if s["errors"] else "success"), msg
