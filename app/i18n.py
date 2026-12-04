"""Mehrsprachigkeit: Referenzsprache ist Englisch (Texte im Code), Übersetzungen stehen in JSON-Sprachdateien
mit dem englischen Originaltext als Schlüssel: {"Save": "Speichern"}.

  app/locales/<sprache>/*.json   – mitgelieferte Übersetzungen (alle Dateien eines Ordners werden zusammengeführt)
  data/locales/<sprache>/*.json  – optional eigene Ergänzungen/Korrekturen auf dem Host (haben Vorrang)

Englisch braucht keine Datei. Fehlt eine Übersetzung, erscheint der englische Text.
Platzhalter in geschweiften Klammern: t("{n} contacts", n=5) – die Übersetzung muss dieselben Namen verwenden.
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any

from .settings import settings

log = logging.getLogger(__name__)

BASE_LANG = "en"
LANGUAGES = {"de": "Deutsch", "en": "English"}
_BUILTIN = Path(__file__).parent / "locales"

_lock = threading.Lock()
_catalogs: dict[str, dict[str, str]] = {}
_current = BASE_LANG


def _load_dir(path: Path, into: dict[str, str]) -> None:
    if not path.is_dir():
        return
    for file in sorted(path.glob("*.json")):
        try:
            data = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("Sprachdatei %s nicht lesbar: %s", file, exc)
            continue
        if not isinstance(data, dict):
            log.warning("Sprachdatei %s: erwartet ein JSON-Objekt {\"englischer Text\": \"Übersetzung\"}", file)
            continue
        into.update({str(k): str(v) for k, v in data.items() if not str(k).startswith("_") and v})


def catalog(lang: str) -> dict[str, str]:
    """Übersetzungen einer Sprache (zwischengespeichert; reload() liest neu)."""
    if lang == BASE_LANG:
        return {}
    with _lock:
        if lang not in _catalogs:
            cat: dict[str, str] = {}
            _load_dir(_BUILTIN / lang, cat)
            _load_dir(settings.data_dir / "locales" / lang, cat)
            _catalogs[lang] = cat
        return _catalogs[lang]


def reload() -> None:
    with _lock:
        _catalogs.clear()


def set_language(lang: str | None) -> None:
    global _current
    _current = lang if lang in LANGUAGES else BASE_LANG


def language() -> str:
    return _current


def t(text: str, **kwargs: Any) -> str:
    """Übersetzt einen englischen Text in die eingestellte Sprache und setzt Platzhalter ein."""
    out = catalog(_current).get(text, text) if _current != BASE_LANG else text
    if kwargs:
        try:
            return out.format(**kwargs)
        except (KeyError, IndexError, ValueError):
            return text.format(**kwargs)  # fehlerhafte Übersetzung -> Original
    return out


def js_catalog(prefix: str = "js:") -> dict[str, str]:
    """Texte für JavaScript (Schlüssel beginnen mit "js:"), ohne Präfix."""
    return {k[len(prefix):]: v for k, v in catalog(_current).items() if k.startswith(prefix)}
