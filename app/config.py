"""Konfiguration (im Webinterface editierbar) als JSON in DATA_DIR/config.json.
API-Secrets werden verschlüsselt abgelegt."""
from __future__ import annotations

import copy
import json
import logging
import os
import re
import threading
from typing import Any

from .crypto import SecretBox
from .settings import settings

log = logging.getLogger(__name__)

# Spaltennamen unterscheiden sich je nach Archiv-Provider (SuperOffice-Doku, archive-providers/reference):
#  - Mitglieder einer Personen-Selektion: ContactPersonStaticSelectionV2 / ContactPersonDynamicSelectionV2
#    -> Firmenname heißt dort "name", E-Mail "personEmail/emailAddress", Firmentelefon "contactPhone/..."
#  - Archiv-Provider "Person": Firmenname "personContact/name", E-Mail "email/emailAddress"
_COMMON_PERSON = {
    "id": "personId", "first": "firstName", "last": "lastName", "title": "title",
    "direct": "personDirectPhone/formattedNumber", "mobile": "personMobilePhone/formattedNumber",
    "private": "personPrivate/formattedNumber", "fax": "personDirectFax/formattedNumber",
}
# Adresse der Firma (Postanschrift). Besuchsadresse: "streetAddress/…" statt "postAddress/…".
_ADDR = {"street": "postAddress/line1", "street2": "postAddress/line2", "zip": "postAddress/zip",
         "city": "postAddress/city", "state": "postAddress/state", "country": "country"}
PRESETS: dict[str, dict[str, str]] = {
    "selection": {**_COMMON_PERSON, **_ADDR, "company": "name", "email": "personEmail/emailAddress",
                  "companyphone": "contactPhone/formattedNumber", "department": "department",
                  "updated": "personUpdatedDate,updatedDate"},
    "archive": {**_COMMON_PERSON, **{k: "personContact/" + v for k, v in _ADDR.items()},
                "company": "personContact/name", "email": "email/emailAddress",
                "companyphone": "personContact/contactPhone/formattedNumber", "department": "personContact/department",
                "updated": "personUpdatedDate,personContact/updatedDate"},
}
_PRESET_FIELDS = [("FirstName", "first"), ("LastName", "last"), ("CompanyName", "company"), ("Title", "title"),
                  ("Department", "department"), ("Email", "email"), ("Business", "direct"),
                  ("Business2", "companyphone"), ("Mobile2", "mobile"), ("Home", "private"), ("BusinessFax", "fax"),
                  # nur für Exchange
                  ("BusinessStreet", "street"), ("BusinessStreet2", "street2"), ("BusinessPostalCode", "zip"),
                  ("BusinessCity", "city"), ("BusinessState", "state"), ("BusinessCountry", "country")]


def preset(source_mode: str) -> dict[str, Any]:
    """Standard-Spalten und -Feldzuordnung für eine SuperOffice-Datenquelle."""
    p = PRESETS.get(source_mode, PRESETS["selection"])
    columns = [p["id"]] + [p[k] for _, k in _PRESET_FIELDS]
    mapping = [{"field": f, "template": "{" + p[k] + "}"} for f, k in _PRESET_FIELDS]
    return {"columns": columns, "mapping": mapping, "key_column": p["id"],
            "updated_columns": p["updated"].split(",")}


DEFAULT_COLUMNS = preset("selection")["columns"]
DEFAULT_MAPPING = preset("selection")["mapping"]

DEFAULT_CONFIG: dict[str, Any] = {
    "sync": {
        "target": "csv",  # csv = Importdatei erzeugen | api = direkt per 3CX-API (nur mit API-Lizenz)
        "csv_split": True,  # zusätzlich Teildateien erzeugen
        "csv_part_size": 500,  # Einträge pro Teildatei
        "enabled": False,
        "interval_minutes": 60,
        "delete_removed": True,
        "max_delete_percent": 30,
        "normalize_numbers": True,
        "normalize_emails": True,
        "skip_without_number": True,
        "incremental": True,  # nur neue/geänderte Datensätze aus SuperOffice laden
        "full_sync_hours": 24,  # spätestens nach dieser Zeit wieder alles vollständig laden
    },
    "superoffice": {
        "environment": "online",  # sod | stage | online
        "tenant": "",  # z.B. Cust12345
        "webapi_url": "",  # optional, überschreibt die automatisch ermittelte URL
        "auth_mode": "system_user",  # system_user | refresh_token
        "client_id": "",
        "client_secret": "",
        "system_user_token": "",
        "private_key": "",
        "refresh_token": "",
        "redirect_uri": "",
        "source_mode": "selection",  # wirksame Quelle: selection | archive | file
        "query_mode": "selection",  # SuperOffice-Abfrageart (selection | archive), bleibt auch bei Quelle „file“
        "selection_id": "",
        "archive_provider": "Person",
        "archive_filter": "",
        "columns": DEFAULT_COLUMNS,
        "key_column": "personId",
        # Spalten mit dem Änderungsdatum (Person, Firma) für den Änderungsabruf
        "updated_columns": preset("selection")["updated_columns"],
        "page_size": 1000,  # Datensätze pro Seite ($top), SuperOffice empfiehlt mind. 1000
    },
    "threecx": {
        "base_url": "",  # z.B. https://pbx.firma.de:5001
        "client_id": "",
        "client_secret": "",
        "verify_tls": True,
    },
    "file": {
        "key_column": "",  # leer = Schlüssel aus Vorname/Nachname/Firma/E-Mail bilden
        "filename": "",
        "uploaded_at": "",
        "rows": 0,
        # eigene Feldzuordnung für die Importdatei (Spaltenüberschriften der Datei statt SuperOffice-Spalten)
        "mapping": [],
    },
    "webhook": {
        "enabled": False,
        "public_url": "",  # öffentlich per HTTPS erreichbare Basis-URL dieser App, z. B. https://sync.firma.de
        "secret": "",  # HMAC-Secret, wird bei der Registrierung erzeugt
        "webhook_id": "",  # ID des in SuperOffice registrierten Webhooks
        "delay_seconds": 60,  # Ereignisse sammeln, dann einmal abgleichen
    },
    "exchange": {
        # Zusätzlicher Abgleich mit einem Kontaktordner einer Shared-Mailbox in Exchange Online (Microsoft Graph)
        "enabled": False,
        "tenant_id": "",  # Verzeichnis-ID (Entra ID)
        "client_id": "",  # Anwendungs-ID der App-Registrierung
        "client_secret": "",
        "mailbox": "",  # z. B. kontakte@firma.de
        "folder": "SuperOffice",  # eigener Kontaktordner in der Mailbox (wird angelegt)
        # True = Standard-Kontaktordner der Mailbox (sprachunabhängig, egal ob „Kontakte“ oder „Contacts“)
        "use_default_folder": False,
    },
    "monitoring": {
        "token": "",  # Zugangsschlüssel für /api/prtg und /api/health (leer = abgeschaltet)
    },
    "general": {
        "language": "de",  # Sprache der Oberfläche und der Protokolle: de | en (Texte in app/locales/<sprache>/*.json)
    },
    "logging": {
        "max_mb": 30,  # maximale Größe je Logdatei (data/logs/app.log)
        "files": 5,  # Anzahl Dateien insgesamt (aktuelle + ältere)
    },
    "mapping": DEFAULT_MAPPING,  # Feldzuordnung für SuperOffice (Selektion/Archiv)
}

SECRET_FIELDS: list[tuple[str, str]] = [
    ("webhook", "secret"),
    ("superoffice", "client_secret"),
    ("superoffice", "system_user_token"),
    ("superoffice", "private_key"),
    ("superoffice", "refresh_token"),
    ("threecx", "client_secret"),
    ("exchange", "client_secret"),
    ("monitoring", "token"),
]

_lock = threading.Lock()
_box = SecretBox(settings.secret_key or "unset")


def _path():
    return settings.data_dir / "config.json"


def _merge(defaults: dict, data: dict) -> dict:
    out = copy.deepcopy(defaults)
    for key, value in (data or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def active_mapping(cfg: dict[str, Any]) -> list[dict[str, str]]:
    """Feldzuordnung der eingestellten Datenquelle: Importdatei oder SuperOffice."""
    if cfg.get("superoffice", {}).get("source_mode") == "file":
        return cfg.get("file", {}).get("mapping") or []
    return cfg.get("mapping") or []


def _template_columns(mapping: list[dict[str, str]]) -> set[str]:
    return {c.strip().lower() for m in mapping for c in re.findall(r"\{([^{}]+)\}", m.get("template", ""))}


def _split_mapping(raw: dict[str, Any], cfg: dict[str, Any]) -> None:
    """Bis 1.7.4 gab es nur eine Feldzuordnung für alle Quellen. Sie wird der Quelle zugeordnet, zu deren
    Spalten sie passt; die andere Quelle bekommt den Standard (SuperOffice) bzw. bleibt leer (Datei,
    wird beim nächsten Hochladen vorgeschlagen)."""
    if "mapping" in (raw.get("file") or {}) or "mapping" not in raw:
        return
    old = raw["mapping"] or []
    used = _template_columns(old)
    so_cols = {c.strip().lower() for c in cfg["superoffice"].get("columns", [])}
    fits_so = bool(used) and len(used & so_cols) * 2 >= len(used)
    mode = cfg["superoffice"].get("source_mode")
    if fits_so:
        cfg["mapping"] = copy.deepcopy(old)
        cfg["file"]["mapping"] = copy.deepcopy(old) if mode == "file" else []
    else:
        cfg["file"]["mapping"] = copy.deepcopy(old)
        cfg["mapping"] = preset(mode if mode in PRESETS else "selection")["mapping"]
    log.info("Feldzuordnung aufgeteilt (SuperOffice / Importdatei); bisherige Zuordnung gehört zu: %s",
             "SuperOffice" if fits_so else "Importdatei")


def load_config() -> dict[str, Any]:
    with _lock:
        path = _path()
        raw: dict[str, Any] = {}
        if path.exists():
            raw = json.loads(path.read_text(encoding="utf-8"))
        cfg = _merge(DEFAULT_CONFIG, raw)
        _split_mapping(raw, cfg)
        if "query_mode" not in (raw.get("superoffice") or {}):  # bis 1.8.0 nur source_mode
            mode = cfg["superoffice"].get("source_mode")
            cfg["superoffice"]["query_mode"] = mode if mode in ("selection", "archive") else "selection"
        warnings = []
        for section, key in SECRET_FIELDS:
            try:
                cfg[section][key] = _box.decrypt(cfg[section].get(key, ""))
            except ValueError as exc:
                cfg[section][key] = ""
                warnings.append(f"{section}.{key}: {exc}")
        cfg["_warnings"] = warnings
        for w in warnings:
            log.warning(w)
        return cfg


def save_config(cfg: dict[str, Any]) -> None:
    with _lock:
        data = copy.deepcopy({k: v for k, v in cfg.items() if not k.startswith("_")})
        for section, key in SECRET_FIELDS:
            data[section][key] = _box.encrypt(data[section].get(key, ""))
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        path = _path()
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)


def update_secret(section: str, key: str, value: str) -> None:
    cfg = load_config()
    cfg[section][key] = value
    save_config(cfg)
