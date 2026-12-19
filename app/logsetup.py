"""Einheitliches Logging: jede Zeile mit Zeitstempel (Zeitzone aus TZ), Ausgabe auf stdout (docker logs)
und zusätzlich in eine rotierende Datei DATA_DIR/logs/app.log.

uvicorn bringt eigene Logger mit eigenem Format (ohne Zeitstempel) mit; diese werden hier auf das
App-Format umgeleitet. uvicorns Zugriffsprotokoll wird abgeschaltet und durch ein eigenes ersetzt
(siehe main.py), weil uvicorn die Adresse *vor* der Auswertung von X-Forwarded-For protokolliert –
hinter einem Reverse Proxy also nur dessen Docker-IP."""
from __future__ import annotations

import logging
import sys
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .i18n import t
from .settings import settings

FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"
DEFAULT_MAX_MB, DEFAULT_FILES = 30, 5
MAX_MB_RANGE, FILES_RANGE = (1, 1000), (1, 50)

_file_handler: RotatingFileHandler | None = None
_file_settings: tuple[int, int] | None = None


class TZFormatter(logging.Formatter):
    """Zeitstempel in der konfigurierten Zeitzone – unabhängig davon, ob im Image tzdata installiert ist."""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, settings.tz)
        return dt.strftime(datefmt or "%Y-%m-%d %H:%M:%S") + f",{int(record.msecs):03d}"


_formatter = TZFormatter(FORMAT)


def log_path() -> Path:
    return settings.data_dir / "logs" / "app.log"


def clamp(max_mb, files) -> tuple[int, int]:
    def num(value, default, lo, hi):
        try:
            return max(lo, min(hi, int(value)))
        except (TypeError, ValueError):
            return default
    return num(max_mb, DEFAULT_MAX_MB, *MAX_MB_RANGE), num(files, DEFAULT_FILES, *FILES_RANGE)


def setup(max_mb=DEFAULT_MAX_MB, files=DEFAULT_FILES) -> None:
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for h in list(root.handlers):
        if h is not _file_handler and not getattr(h, "keep_on_setup", False):  # z. B. Zähler fürs Monitoring
            root.removeHandler(h)
    stream = logging.StreamHandler(sys.stdout)
    stream.setFormatter(_formatter)
    root.addHandler(stream)
    # uvicorn-Logger ins App-Format umleiten
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        lg = logging.getLogger(name)
        lg.handlers.clear()
        lg.propagate = True
    logging.getLogger("uvicorn.access").disabled = True  # ersetzt durch eigenes Zugriffsprotokoll
    # httpx protokolliert sonst jede einzelne Anfrage an SuperOffice/3CX samt URL (Paging, tausende Kontakte);
    # die Details eines Laufs stehen im Lauf-Protokoll der Statusseite.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    configure_file(max_mb, files)


def configure_file(max_mb, files) -> None:
    """Rotierende Logdatei (neu) einrichten. files = Gesamtzahl Dateien (app.log + Archive)."""
    global _file_handler, _file_settings
    wanted = clamp(max_mb, files)
    if _file_handler is not None and _file_settings == wanted:
        return
    root = logging.getLogger()
    path = log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(path, maxBytes=wanted[0] * 1024 * 1024,
                                      backupCount=wanted[1] - 1, encoding="utf-8")
    except OSError as exc:
        logging.getLogger(__name__).error(t("Cannot write log file {path}: {exc}",
                                            path=path, exc=exc))
        return
    handler.setFormatter(_formatter)
    if _file_handler is not None:
        root.removeHandler(_file_handler)
        _file_handler.close()
    root.addHandler(handler)
    first = _file_handler is None
    _file_handler, _file_settings = handler, wanted
    if not first:
        logging.getLogger(__name__).info(t("Log file: max. {mb} MB per file, {files} files",
                                           mb=wanted[0], files=wanted[1]))
