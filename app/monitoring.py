"""Monitoring für PRTG (oder jedes andere System, das JSON / XML liest) – nach dem Vorbild von mailrouter-office365.

* GET /api/prtg?token=…   – für den PRTG-Sensor „HTTP Daten (erweitert)“ / "HTTP Data Advanced"
                            (JSON, oder &format=xml)
* GET /api/health?token=… – schlichtes JSON (status ok / warning / error + alle Werte), HTTP 503 bei Fehler

Kanal „Health“: 0 = OK, 1 = Warnung, 2 = Fehler – mit Grenzwerten, damit der Sensor von selbst gelb / rot wird
(PRTG übernimmt die Grenzwerte beim Anlegen eines Kanals). Die Kanalnamen sind bewusst englisch und fest:
PRTG erkennt Kanäle am Namen, ein Sprachwechsel der App soll keine neuen Kanäle erzeugen. Die Sensor-Meldung
(„text“) ist nur der Status 0 / 1 / 2; der ausführliche Text (in der eingestellten Sprache) steht in /api/health.
"""
from __future__ import annotations

import collections
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from xml.sax.saxutils import escape

log = logging.getLogger(__name__)

CACHE_SECONDS = 25            # PRTG fragt meist jede Minute; mehrere Sensoren teilen sich die Werte
LONG_RUN_SECONDS = 3600       # ein Lauf, der länger dauert, ist verdächtig (hängt?) -> Warnung
OK, WARNING, ERROR = 0, 1, 2
HEALTH_TEXT = {OK: "OK", WARNING: "Warning", ERROR: "Error"}
REAL_TRIGGERS = ("schedule", "manual", "full", "webhook")   # ohne Probelauf und Bereinigen

_cache: tuple[float, "Metrics"] | None = None
_cache_lock = threading.Lock()


def new_token() -> str:
    return secrets.token_urlsafe(24)


# ------------------------------------------------------------- Log-Zähler
class LogCounter(logging.Handler):
    """Zählt Fehler und Warnungen im Protokoll (seit dem Start, höchstens die letzten 24 Stunden)."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.keep_on_setup = True
        self._times: dict[int, collections.deque] = {logging.WARNING: collections.deque(),
                                                     logging.ERROR: collections.deque()}
        self._lock2 = threading.Lock()

    def emit(self, record: logging.LogRecord) -> None:
        level = logging.ERROR if record.levelno >= logging.ERROR else logging.WARNING
        with self._lock2:
            q = self._times[level]
            q.append(record.created)
            if len(q) > 100000:
                q.popleft()

    def counts(self, now: float | None = None) -> tuple[int, int]:
        """(Fehler, Warnungen) der letzten 24 Stunden."""
        limit = (now or time.time()) - 24 * 3600
        with self._lock2:
            for q in self._times.values():
                while q and q[0] < limit:
                    q.popleft()
            return len(self._times[logging.ERROR]), len(self._times[logging.WARNING])


log_counter = LogCounter()


def install_log_counter() -> None:
    root = logging.getLogger()
    if log_counter not in root.handlers:
        root.addHandler(log_counter)


# ---------------------------------------------------------------- Werte
@dataclass
class Metrics:
    health: int = OK
    problems: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    schedule_enabled: int = 0
    interval_minutes: int = 0
    running: int = 0
    running_seconds: int = 0               # Dauer des laufenden Laufs
    last_result: int = -1                  # letzter echter Lauf: 0 ok, 1 Warnung, 2 Fehler, -1 noch keiner
    last_run_age: int = -1                 # Sekunden seit dem Ende des letzten echten Laufs
    last_success_age: int = -1             # Sekunden seit dem letzten erfolgreichen Lauf (auch mit Warnung)
    last_duration: int = 0
    last_source: int = 0
    last_created: int = 0
    last_updated: int = 0
    last_deleted: int = 0
    last_unchanged: int = 0
    last_skipped: int = 0
    last_errors: int = 0
    runs_24h: int = 0
    runs_failed_24h: int = 0
    runs_warning_24h: int = 0
    contacts: int = 0                      # Kontakte im Ziel (3CX-API: verwaltete Kontakte, CSV: Einträge der Datei)
    webhook_registered: int = 0
    webhook_age: int = -1                  # Sekunden seit dem letzten Webhook-Ereignis
    errors_logged: int = 0
    warnings_logged: int = 0
    db_size_mb: float = 0.0
    target: str = ""
    source: str = ""
    version: str = ""
    collected: str = ""

    @property
    def text(self) -> str:
        from . import __version__
        from .i18n import t
        head = {OK: t("OK"), WARNING: t("Warning"), ERROR: t("Error")}[self.health]
        if self.problems or self.warnings:
            head += ": " + "; ".join(self.problems + self.warnings)
        elif self.last_result < 0:
            head += " – " + t("no sync yet")
        else:
            head += " – " + t("last sync {minutes} min ago: {source} records, {created} new, {updated} changed, "
                              "{deleted} deleted",
                              minutes=max(0, self.last_run_age) // 60, source=self.last_source,
                              created=self.last_created, updated=self.last_updated, deleted=self.last_deleted)
        return f"{head} · 3CX-SuperOffice-Sync {__version__}"[:2000]


def _age(iso: str | None, now: datetime) -> int:
    if not iso:
        return -1
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return -1
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, int((now - dt).total_seconds()))


def stale_limit(interval_minutes: int) -> int:
    """Ab wann (Sekunden ohne erfolgreichen Lauf) der Planer als ausgefallen gilt."""
    interval = max(5, int(interval_minutes or 60)) * 60
    return max(3 * interval, interval + 1800)


def collect(use_cache: bool = True, now: datetime | None = None) -> Metrics:
    global _cache
    if use_cache:
        with _cache_lock:
            if _cache and time.monotonic() - _cache[0] < CACHE_SECONDS:
                return _cache[1]
    m = _collect(now or datetime.now(timezone.utc))
    with _cache_lock:
        _cache = (time.monotonic(), m)
    return m


def clear_cache() -> None:
    global _cache
    with _cache_lock:
        _cache = None


def _collect(now: datetime) -> Metrics:
    from . import __version__, db
    from .config import load_config
    from .i18n import t
    from .scheduler import scheduler

    m = Metrics(version=__version__, collected=now.isoformat(timespec="seconds"))
    try:
        cfg = load_config()
    except Exception as exc:  # noqa: BLE001
        m.health = ERROR
        m.problems.append(t("configuration cannot be read: {error}", error=exc))
        return m
    for w in cfg.get("_warnings", []):
        m.problems.append(t("secret cannot be decrypted ({field})", field=w.split(":")[0]))

    sync = cfg["sync"]
    m.schedule_enabled = int(bool(sync.get("enabled")))
    m.interval_minutes = int(sync.get("interval_minutes") or 60)
    m.target = sync.get("target", "csv")
    m.source = cfg["superoffice"].get("source_mode", "")
    m.webhook_registered = int(bool(cfg["webhook"].get("webhook_id")))
    if m.webhook_registered:
        m.webhook_age = _age(db.get_state("last_webhook_at") or None, now)

    # laufender Lauf
    m.running = int(bool(scheduler.running))
    if scheduler.running and scheduler.current_run_id:
        current = db.get_run(scheduler.current_run_id)
        if current:
            m.running_seconds = _age(current["started_at"], now)

    # letzter echter Lauf (ohne Probelauf / Bereinigen) und letzter erfolgreicher
    last = db.last_run(REAL_TRIGGERS)
    if last:
        m.last_result = {"success": OK, "warning": WARNING}.get(last["status"], ERROR)
        m.last_run_age = _age(last["finished_at"], now)
        started, finished = _age(last["started_at"], now), m.last_run_age
        m.last_duration = max(0, started - finished) if started >= 0 and finished >= 0 else 0
        m.last_source, m.last_created, m.last_updated = last["source_count"], last["created"], last["updated"]
        m.last_deleted, m.last_unchanged = last["deleted"], last["unchanged"]
        m.last_skipped, m.last_errors = last["skipped"], last["errors"]
    success = db.last_run(REAL_TRIGGERS, statuses=("success", "warning"))
    if success:
        m.last_success_age = _age(success["finished_at"], now)

    since = (now - timedelta(hours=24)).isoformat(timespec="seconds")
    counts = db.run_counts_since(since, REAL_TRIGGERS)
    m.runs_24h = sum(counts.values())
    m.runs_failed_24h = counts.get("error", 0)
    m.runs_warning_24h = counts.get("warning", 0)

    m.contacts = db.count_mappings() if m.target == "api" else db.count_export_hashes()
    m.errors_logged, m.warnings_logged = log_counter.counts(now.timestamp())
    m.db_size_mb = round(db.size_bytes() / 1024 / 1024, 2)

    # Bewertung
    if last and last["status"] == "error":
        m.problems.append(t("last sync failed: {message}", message=(last["message"] or "")[:150]))
    if m.schedule_enabled:
        limit = stale_limit(m.interval_minutes)
        uptime = time.time() - scheduler.started
        if m.last_success_age < 0 and uptime > limit:
            m.problems.append(t("no successful sync yet"))
        elif m.last_success_age > limit:
            m.problems.append(t("no successful sync for {minutes} minutes", minutes=m.last_success_age // 60))
    if m.running_seconds > LONG_RUN_SECONDS:
        m.warnings.append(t("sync has been running for {minutes} minutes", minutes=m.running_seconds // 60))
    if last and last["status"] == "warning":
        m.warnings.append(t("last sync finished with warnings: {message}", message=(last["message"] or "")[:150]))
    if m.runs_failed_24h and not (last and last["status"] == "error"):
        m.warnings.append(t("{n} sync(s) failed in the last 24 h", n=m.runs_failed_24h))
    m.health = ERROR if m.problems else WARNING if m.warnings else OK
    return m


# ---------------------------------------------------------------- PRTG-Format
def _ch(name: str, value, unit: str = "Count", **extra) -> dict:
    c = {"channel": name, "value": value, "unit": unit}
    if isinstance(value, float):
        c["float"] = 1
        c["decimalmode"] = "2"
    c.update(extra)
    return c


def channels(m: Metrics) -> list[dict]:
    age = {}
    if m.schedule_enabled:  # PRTG übernimmt Grenzwerte nur beim Anlegen des Kanals
        age = dict(limitmode=1, limitmaxerror=stale_limit(m.interval_minutes),
                   limiterrormsg="no successful sync for too long")
    return [
        _ch("Health", m.health, "Custom", customunit="0=OK 1=Warn 2=Err", limitmode=1, limitmaxwarning=0,
            limitmaxerror=1, limitwarningmsg="3CX-SuperOffice-Sync needs attention",
            limiterrormsg="3CX-SuperOffice-Sync has a problem"),
        _ch("Automatic sync enabled", m.schedule_enabled, "Custom", customunit="1=yes"),
        _ch("Sync running", m.running, "Custom", customunit="1=yes"),
        _ch("Current run duration", m.running_seconds, "TimeSeconds", limitmode=1,
            limitmaxwarning=LONG_RUN_SECONDS, limitwarningmsg="sync is running unusually long"),
        _ch("Last run result", m.last_result, "Custom", customunit="0=OK 1=Warn 2=Err", limitmode=1,
            limitmaxwarning=0, limitmaxerror=1),
        _ch("Time since last successful sync", m.last_success_age, "TimeSeconds", **age),
        _ch("Last run duration", m.last_duration, "TimeSeconds"),
        _ch("Last run: source records", m.last_source),
        _ch("Last run: new", m.last_created),
        _ch("Last run: changed", m.last_updated),
        _ch("Last run: deleted", m.last_deleted),
        _ch("Last run: unchanged", m.last_unchanged),
        _ch("Last run: skipped", m.last_skipped),
        _ch("Last run: errors", m.last_errors, limitmode=1, limitmaxwarning=0),
        _ch("Runs 24h", m.runs_24h),
        _ch("Failed runs 24h", m.runs_failed_24h, limitmode=1, limitmaxwarning=0),
        _ch("Runs with warnings 24h", m.runs_warning_24h),
        _ch("Contacts in target", m.contacts),
        _ch("Time since last webhook event", m.webhook_age, "TimeSeconds"),
        _ch("Errors logged 24h", m.errors_logged),
        _ch("Warnings logged 24h", m.warnings_logged),
        _ch("Database size", float(m.db_size_mb), "Custom", customunit="MB"),
    ]


def prtg_json(m: Metrics) -> dict:
    # Sensor-Meldung nur der Status (0 / 1 / 2) – der ausführliche Text steht in /api/health
    return {"prtg": {"result": channels(m), "text": str(m.health)}}


_XML_TAGS = {"channel": "Channel", "value": "Value", "unit": "Unit", "customunit": "CustomUnit",
             "limitmode": "LimitMode", "limitmaxwarning": "LimitMaxWarning", "limitmaxerror": "LimitMaxError",
             "limitwarningmsg": "LimitWarningMsg", "limiterrormsg": "LimitErrorMsg", "float": "Float",
             "decimalmode": "DecimalMode"}


def prtg_xml(m: Metrics) -> str:
    parts = ['<?xml version="1.0" encoding="UTF-8"?>', "<prtg>"]
    for c in channels(m):
        parts.append("  <result>")
        for k, v in c.items():
            tag = _XML_TAGS.get(k, k[:1].upper() + k[1:])
            parts.append(f"    <{tag}>{escape(str(v))}</{tag}>")
        parts.append("  </result>")
    parts.append(f"  <text>{m.health}</text>")
    parts.append("</prtg>")
    return "\n".join(parts)


def prtg_error(text: str) -> dict:
    return {"prtg": {"error": 1, "text": text}}


def health_json(m: Metrics) -> dict:
    """Schlichtes JSON (nicht PRTG-spezifisch) – z. B. für Uptime Kuma oder eigene Skripte."""
    data = {k: v for k, v in m.__dict__.items() if k not in ("problems", "warnings")}
    return {"status": HEALTH_TEXT[m.health].lower(), "text": m.text, "problems": m.problems,
            "warnings": m.warnings, **data}
