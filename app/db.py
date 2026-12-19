"""SQLite: Synchronisationsläufe (Historie) und Zuordnung SuperOffice -> 3CX."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from typing import Any

from .settings import settings

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None

MAX_RUNS = 500

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    trigger TEXT NOT NULL,
    source_count INTEGER DEFAULT 0,
    created INTEGER DEFAULT 0,
    updated INTEGER DEFAULT 0,
    deleted INTEGER DEFAULT 0,
    unchanged INTEGER DEFAULT 0,
    skipped INTEGER DEFAULT 0,
    errors INTEGER DEFAULT 0,
    message TEXT DEFAULT '',
    log TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS contacts (
    so_key TEXT PRIMARY KEY,
    tcx_id TEXT NOT NULL,
    hash TEXT NOT NULL,
    display TEXT DEFAULT '',
    updated_at TEXT NOT NULL
);
-- Letzter Stand der Quelldaten (für den Änderungsabruf: nur neue/geänderte Datensätze laden)
CREATE TABLE IF NOT EXISTS source_rows (
    so_key TEXT PRIMARY KEY,
    row TEXT NOT NULL
);
-- Inhalt der zuletzt erzeugten 3CX-Importdatei (für die Statistik neu/geändert/entfernt beim Ziel CSV)
CREATE TABLE IF NOT EXISTS export_contacts (
    so_key TEXT PRIMARY KEY,
    hash TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

STAT_FIELDS = ("source_count", "created", "updated", "deleted", "unchanged", "skipped", "errors")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(settings.data_dir / "sync.db", check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
    return _conn


def init() -> None:
    with _lock:
        c = _db()
        c.executescript(SCHEMA)
        # Beim Neustart abgebrochene Läufe markieren
        c.execute(
            "UPDATE runs SET status='error', finished_at=?, message='Aborted (restart)' "
            "WHERE status='running'",
            (now_iso(),),
        )
        c.commit()


# --- Läufe ------------------------------------------------------------------

def create_run(trigger: str) -> int:
    with _lock:
        c = _db()
        cur = c.execute(
            "INSERT INTO runs (started_at, status, trigger) VALUES (?, 'running', ?)",
            (now_iso(), trigger),
        )
        c.execute(
            "DELETE FROM runs WHERE id NOT IN (SELECT id FROM runs ORDER BY id DESC LIMIT ?)",
            (MAX_RUNS,),
        )
        c.commit()
        return int(cur.lastrowid)


def update_run_log(run_id: int, log_text: str, stats: dict[str, int]) -> None:
    with _lock:
        c = _db()
        sets = ", ".join(f"{k}=?" for k in STAT_FIELDS)
        c.execute(
            f"UPDATE runs SET log=?, {sets} WHERE id=?",
            (log_text, *[int(stats.get(k, 0)) for k in STAT_FIELDS], run_id),
        )
        c.commit()


def finish_run(run_id: int, status: str, stats: dict[str, int], message: str, log_text: str) -> None:
    with _lock:
        c = _db()
        sets = ", ".join(f"{k}=?" for k in STAT_FIELDS)
        c.execute(
            f"UPDATE runs SET finished_at=?, status=?, message=?, log=?, {sets} WHERE id=?",
            (now_iso(), status, message[:1000], log_text,
             *[int(stats.get(k, 0)) for k in STAT_FIELDS], run_id),
        )
        c.commit()


def list_runs(limit: int = 50) -> list[dict[str, Any]]:
    with _lock:
        rows = _db().execute(
            "SELECT id, started_at, finished_at, status, trigger, source_count, created, updated, "
            "deleted, unchanged, skipped, errors, message FROM runs ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]


def get_run(run_id: int) -> dict[str, Any] | None:
    with _lock:
        row = _db().execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return dict(row) if row else None


def last_finished_at(exclude_trigger: str = "dryrun") -> str | None:
    with _lock:
        row = _db().execute(
            "SELECT finished_at FROM runs WHERE finished_at IS NOT NULL AND trigger != ? "
            "ORDER BY id DESC LIMIT 1",
            (exclude_trigger,),
        ).fetchone()
        return row["finished_at"] if row else None


def last_run(triggers: tuple[str, ...], statuses: tuple[str, ...] | None = None) -> dict[str, Any] | None:
    """Letzter abgeschlossener Lauf mit einem der Auslöser (und ggf. einem der Status) – für das Monitoring."""
    sql = (f"SELECT * FROM runs WHERE finished_at IS NOT NULL AND status != 'running' "
           f"AND trigger IN ({','.join('?' * len(triggers))})")
    args: list[Any] = list(triggers)
    if statuses:
        sql += f" AND status IN ({','.join('?' * len(statuses))})"
        args += list(statuses)
    with _lock:
        row = _db().execute(sql + " ORDER BY id DESC LIMIT 1", args).fetchone()
        return dict(row) if row else None


def run_counts_since(since_iso: str, triggers: tuple[str, ...]) -> dict[str, int]:
    """Anzahl abgeschlossener Läufe je Status seit einem Zeitpunkt (UTC, ISO)."""
    with _lock:
        rows = _db().execute(
            f"SELECT status, COUNT(*) AS n FROM runs WHERE finished_at IS NOT NULL AND status != 'running' "
            f"AND started_at >= ? AND trigger IN ({','.join('?' * len(triggers))}) GROUP BY status",
            (since_iso, *triggers),
        ).fetchall()
        return {r["status"]: int(r["n"]) for r in rows}


def size_bytes() -> int:
    """Größe der Datenbank samt WAL-Datei."""
    total = 0
    for suffix in ("", "-wal"):
        try:
            total += (settings.data_dir / f"sync.db{suffix}").stat().st_size
        except OSError:
            pass
    return total


# --- Zuordnungen --------------------------------------------------------------

def get_mappings() -> dict[str, dict[str, str]]:
    with _lock:
        rows = _db().execute("SELECT so_key, tcx_id, hash FROM contacts").fetchall()
        return {r["so_key"]: {"tcx_id": r["tcx_id"], "hash": r["hash"]} for r in rows}


def upsert_mapping(so_key: str, tcx_id: str, hash_: str, display: str) -> None:
    with _lock:
        c = _db()
        c.execute(
            "INSERT INTO contacts (so_key, tcx_id, hash, display, updated_at) VALUES (?,?,?,?,?) "
            "ON CONFLICT(so_key) DO UPDATE SET tcx_id=excluded.tcx_id, hash=excluded.hash, "
            "display=excluded.display, updated_at=excluded.updated_at",
            (so_key, tcx_id, hash_, display, now_iso()),
        )
        c.commit()


def delete_mapping(so_key: str) -> None:
    with _lock:
        c = _db()
        c.execute("DELETE FROM contacts WHERE so_key=?", (so_key,))
        c.commit()


def count_mappings() -> int:
    with _lock:
        return int(_db().execute("SELECT COUNT(*) FROM contacts").fetchone()[0])


# --- Quelldaten-Stand und Zustandswerte -------------------------------------------

def get_state(key: str, default: str = "") -> str:
    with _lock:
        row = _db().execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default


def set_state(**values: str) -> None:
    with _lock:
        c = _db()
        c.executemany("INSERT INTO state (key, value) VALUES (?, ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      [(k, str(v)) for k, v in values.items()])
        c.commit()


def get_source_rows() -> dict[str, dict[str, Any]]:
    with _lock:
        rows = _db().execute("SELECT so_key, row FROM source_rows").fetchall()
        return {r["so_key"]: json.loads(r["row"]) for r in rows}


def replace_source_rows(rows: dict[str, dict[str, Any]], **state: str) -> None:
    """Ersetzt den gespeicherten Quelldaten-Stand atomar (zusammen mit Zustandswerten)."""
    with _lock:
        c = _db()
        with c:
            c.execute("DELETE FROM source_rows")
            c.executemany("INSERT INTO source_rows (so_key, row) VALUES (?, ?)",
                          [(k, json.dumps(v, ensure_ascii=False)) for k, v in rows.items()])
            c.executemany("INSERT INTO state (key, value) VALUES (?, ?) "
                          "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                          [(k, str(v)) for k, v in state.items()])


def get_export_hashes() -> dict[str, str]:
    with _lock:
        return {r["so_key"]: r["hash"] for r in _db().execute("SELECT so_key, hash FROM export_contacts")}


def count_export_hashes() -> int:
    with _lock:
        return int(_db().execute("SELECT COUNT(*) FROM export_contacts").fetchone()[0])


def replace_export_hashes(hashes: dict[str, str]) -> None:
    with _lock:
        c = _db()
        with c:
            c.execute("DELETE FROM export_contacts")
            c.executemany("INSERT INTO export_contacts (so_key, hash) VALUES (?, ?)", list(hashes.items()))
            c.execute("INSERT INTO state (key, value) VALUES ('export_hashes', '1') "
                      "ON CONFLICT(key) DO UPDATE SET value='1'")


def clear_source_rows() -> None:
    with _lock:
        c = _db()
        with c:
            c.execute("DELETE FROM source_rows")
            c.execute("DELETE FROM state WHERE key IN ('source_fingerprint', 'last_full_at', 'last_source_at')")
