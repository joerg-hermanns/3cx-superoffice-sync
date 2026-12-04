"""Hintergrund-Scheduler (läuft im selben Prozess wie das Webinterface)."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime

from . import db
from .config import load_config
from .i18n import t
from .sync import RunLogger, run_purge, run_sync

log = logging.getLogger(__name__)

_TRIGGERS = {"schedule": "Schedule", "manual": "manual", "dryrun": "Dry run", "purge": "Purge",
             "full": "Full sync", "webhook": "Webhook"}
_LEVELS = {"success": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}
_STATUS = {"success": "successful", "warning": "mit Warnung", "error": "mit Fehler"}


def summary_line(run_id: int, trigger: str, status: str, stats: dict[str, int], message: str,
                 seconds: float) -> str:
    """Zusammenfassung eines Laufs für das Logfile (eine Zeile)."""
    counts = t("source {source}, new {created}, changed {updated}, deleted {deleted}, unchanged {unchanged}, skipped {skipped}, errors {errors}",
               source=stats.get('source_count', 0), created=stats.get('created', 0),
               updated=stats.get('updated', 0), deleted=stats.get('deleted', 0),
               unchanged=stats.get('unchanged', 0), skipped=stats.get('skipped', 0),
               errors=stats.get('errors', 0))
    kw = dict(run_id=run_id, trigger=t(_TRIGGERS.get(trigger, trigger)), seconds=seconds, counts=counts,
              message=message)
    # je Status ein eigener Text (Satzstellung unterscheidet sich je Sprache)
    if status == "success":
        return t("Run #{run_id} ({trigger}) finished successfully after {seconds:.0f} s – {counts} – {message}", **kw)
    if status == "warning":
        return t("Run #{run_id} ({trigger}) finished with warnings after {seconds:.0f} s – {counts} – {message}", **kw)
    if status == "error":
        return t("Run #{run_id} ({trigger}) finished with errors after {seconds:.0f} s – {counts} – {message}", **kw)
    return t("Run #{run_id} ({trigger}) finished {status} after {seconds:.0f} s – {counts} – {message}",
             status=_STATUS.get(status, status), **kw)


def _ts(iso: str | None) -> float | None:
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return None


class Scheduler:
    def __init__(self) -> None:
        self.started = time.time()
        self.running = False
        self.current_run_id: int | None = None
        self.next_run: float | None = None
        self.webhook_due: float | None = None  # Zeitpunkt des Abgleichs nach Webhook-Ereignissen
        self._wake = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()

    def wake(self) -> None:
        self._wake.set()

    def trigger(self, dry_run: bool = False, purge: bool = False, full: bool = False) -> bool:
        if self.running:
            return False
        self.running = True  # sofort belegen, um Doppelstarts zu verhindern
        kind = "purge" if purge else ("dryrun" if dry_run else ("full" if full else "manual"))
        task = asyncio.create_task(self._run(kind, dry_run, full))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return True

    def notify_change(self, delay_seconds: int) -> None:
        """Webhook-Ereignis: Abgleich nach kurzer Wartezeit (weitere Ereignisse werden gesammelt)."""
        if self.webhook_due is None:
            self.webhook_due = time.time() + max(5, delay_seconds)
        self._wake.set()

    async def _run(self, trigger: str, dry_run: bool, full: bool = False) -> None:
        self.running = True
        run_id = db.create_run(trigger)
        self.current_run_id = run_id
        logger = RunLogger(run_id)
        started = time.monotonic()
        log.info(t("Run #{run_id} ({trigger}) started", run_id=run_id, trigger=t(_TRIGGERS.get(trigger, trigger))))
        try:
            if trigger == "purge":
                status, message = await run_purge(load_config(), logger)
            else:
                status, message = await run_sync(load_config(), logger, dry_run, full)
        except Exception as exc:  # noqa: BLE001
            log.exception(t("Sync failed"))
            logger.error(t("Aborted: {exc}", exc=exc))
            status, message = "error", str(exc) or exc.__class__.__name__
        log.log(_LEVELS.get(status, logging.INFO),
                summary_line(run_id, trigger, status, logger.stats, message, time.monotonic() - started))
        try:
            db.finish_run(run_id, status, logger.stats, message, logger.text())
        finally:
            self.running = False
            self.current_run_id = None
            self._wake.set()

    async def loop(self) -> None:
        await asyncio.sleep(5)
        while True:
            try:
                cfg = load_config()["sync"]
                if self.webhook_due is not None and time.time() >= self.webhook_due and not self.running:
                    self.webhook_due = None  # Ereignisse während des Laufs setzen einen neuen Termin
                    await self._run("webhook", False)
                    continue
                if cfg.get("enabled"):
                    interval = max(5, int(cfg.get("interval_minutes", 60))) * 60
                    base = _ts(db.last_finished_at()) or self.started
                    self.next_run = base + interval
                    if time.time() >= self.next_run and not self.running:
                        await self._run("schedule", False)
                        continue
                    timeout = max(1.0, min(self.next_run - time.time(), 60.0))
                else:
                    self.next_run = None
                    timeout = 60.0
                if self.webhook_due is not None:
                    timeout = max(1.0, min(timeout, self.webhook_due - time.time()))
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout)
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                log.exception(t("Error in scheduler"))
                await asyncio.sleep(30)


scheduler = Scheduler()
