"""Webinterface (FastAPI) + Start des Hintergrund-Schedulers."""
from __future__ import annotations

import asyncio
import copy
import hmac
import html
import json
import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile as StarletteUploadFile
from starlette.middleware.sessions import SessionMiddleware

from . import access as acc
from . import db, logsetup
from .proxy import TrustedProxyMiddleware
from .config import SECRET_FIELDS, load_config, preset, save_config
from .crypto import verify_password
from .scheduler import scheduler
from . import __version__
from .settings import settings
from .superoffice import (CLAIM_CTX, CLAIM_SYSTEM_TOKEN, PAGE_SIZE_DEFAULT, WEBHOOK_EVENTS,
                          WEBHOOK_STATES, SuperOfficeClient, SuperOfficeError, authorize_url,
                          clamp_page_size, exchange_code, jwt_claims, new_state, webhook_signature)
from .exchange import FIELD_MAP as EXCHANGE_FIELDS, ExchangeClient, ExchangeError, validate as validate_exchange
from .export3cx import export_file, export_info
from .importfile import (MAX_BYTES, ImportError_, current_file, guess_key, read_rows,
                         store_upload, suggest_mapping)
from .sync import MAPPING_FIELDS, build_contact, load_source
from .threecx import ThreeCXClient, ThreeCXError

logsetup.setup()
log = logging.getLogger("app")
log.info("3CX-SuperOffice-Sync %s startet", __version__)

settings.validate()
_log_cfg = load_config().get("logging", {})
logsetup.configure_file(_log_cfg.get("max_mb"), _log_cfg.get("files"))

BASE = Path(__file__).parent


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init()
    task = asyncio.create_task(scheduler.loop())
    yield
    task.cancel()


app = FastAPI(title="3CX-SuperOffice-Sync", version=__version__, lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    session_cookie="tcxsync_session",
    max_age=settings.session_hours * 3600,
    same_site="lax",  # "strict" würde den OAuth-Rücksprung von SuperOffice brechen; POSTs sind per CSRF-Token geschützt

    https_only=settings.cookie_secure,
)
access = acc.AccessList(settings.data_dir / acc.FILE_NAME)
_denied_logged: dict[str, float] = {}
WEBHOOK_PATH = "/webhook/superoffice"
WEBHOOK_MAX_BYTES = 256 * 1024


@app.middleware("http")
async def access_list_guard(request: Request, call_next):
    """Nur Adressen aus data/access.txt dürfen das Webinterface benutzen – noch vor Login und CSRF."""
    if request.url.path == "/healthz":  # Docker-Healthcheck im Container
        return await call_next(request)
    if request.url.path == WEBHOOK_PATH and request.method == "POST":
        # Aufrufe kommen von SuperOffice-Servern (Adressen unbekannt); geschützt durch die HMAC-Signatur
        return await call_next(request)
    ip = _client_ip(request)
    ok, _ = await run_in_threadpool(access.check, ip)
    if ok:
        return await call_next(request)
    now = time.time()
    if now - _denied_logged.get(ip, 0) > 600:  # Log nicht fluten
        _denied_logged[ip] = now
        log.warning("Zugriff verweigert für %s – Adresse steht nicht in der Zugriffsliste (%s)",
                    ip, access.path.name)
    return HTMLResponse(
        "<!doctype html><meta charset='utf-8'><title>Zugriff verweigert</title><h1>Zugriff verweigert</h1>"
        f"<p>Das Webinterface kann von Ihrer Adresse ({html.escape(ip)}) nicht benutzt werden.</p>",
        status_code=403, headers={"Cache-Control": "no-store"},
    )


_access_log = logging.getLogger("http")
_QUIET_PATHS = ("/healthz", "/api/status")  # Healthcheck und Status-Abfrage der Statusseite (alle 5 s)


@app.middleware("http")
async def access_logger(request: Request, call_next):
    """Zugriffsprotokoll mit der echten Client-IP (nach Auswertung von X-Forwarded-For durch
    TrustedProxyMiddleware). Ohne Query-String, damit z. B. OAuth-Codes nicht im Log landen."""
    start = time.perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        path = request.url.path
        if path not in _QUIET_PATHS and not path.startswith("/static/"):
            _access_log.info('%s "%s %s" %d %d ms', _client_ip(request), request.method, path, status,
                             (time.perf_counter() - start) * 1000)


# Muss als letztes hinzugefügt werden (= äußerste Schicht): setzt die echte Client-IP vor allen anderen Prüfungen
app.add_middleware(TrustedProxyMiddleware)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")


# --- Template-Helfer --------------------------------------------------------------

def fmt_dt(value: Any) -> str:
    if not value:
        return "–"
    try:
        dt = datetime.fromisoformat(value) if isinstance(value, str) else datetime.fromtimestamp(value)
        if dt.tzinfo is None:
            dt = dt.astimezone()
        return dt.astimezone(settings.tz).strftime("%d.%m.%Y %H:%M:%S")
    except (ValueError, TypeError, OSError):
        return str(value)


def duration(run: dict[str, Any]) -> str:
    try:
        start = datetime.fromisoformat(run["started_at"])
        end = datetime.fromisoformat(run["finished_at"])
        sec = int((end - start).total_seconds())
        return f"{sec // 60}:{sec % 60:02d} min" if sec >= 60 else f"{sec} s"
    except (TypeError, ValueError, KeyError):
        return "–"


STATUS_LABELS = {"running": "läuft", "success": "erfolgreich", "warning": "Warnung", "error": "Fehler"}
TRIGGER_LABELS = {"schedule": "Zeitplan", "manual": "manuell", "dryrun": "Testlauf",
                  "purge": "Bereinigung", "full": "Vollabgleich", "webhook": "Webhook"}

templates.env.filters["dt"] = fmt_dt
# Versionskennung für CSS/JS-URLs: App-Version plus Änderungszeit von app/static, damit Browser nach einem
# Update (oder einer lokalen Änderung) nicht die alte Datei aus dem Cache verwenden
ASSET_V = f"{__version__}-" + format(int(max(p.stat().st_mtime for p in (BASE / "static").iterdir())), "x")
templates.env.globals.update(
    duration=duration, STATUS_LABELS=STATUS_LABELS, TRIGGER_LABELS=TRIGGER_LABELS, asset_v=ASSET_V,
    version=__version__,
)


def render(request: Request, name: str, **ctx: Any) -> HTMLResponse:
    ctx.setdefault("user", request.session.get("user"))
    ctx.setdefault("csrf", request.session.get("csrf", ""))
    return templates.TemplateResponse(request, name, ctx)


# --- Authentifizierung --------------------------------------------------------------

class NotAuthenticated(Exception):
    pass


@app.exception_handler(NotAuthenticated)
async def _not_auth(request: Request, _: NotAuthenticated):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": "nicht angemeldet"}, status_code=401)
    return RedirectResponse("/login", status_code=303)


def require_user(request: Request) -> str:
    user = request.session.get("user")
    if not user or user != settings.admin_username:
        raise NotAuthenticated()
    return user


def check_csrf(request: Request, token: str | None) -> None:
    expected = request.session.get("csrf", "")
    if not token or not expected or not hmac.compare_digest(str(token), expected):
        raise HTTPException(status_code=403, detail="Ungültiges CSRF-Token – Seite neu laden")


_failures: dict[str, list[float]] = {}
LOCK_AFTER, LOCK_WINDOW = 5, 15 * 60


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "?"


def _locked(ip: str) -> bool:
    now = time.time()
    recent = [t for t in _failures.get(ip, []) if t > now - LOCK_WINDOW]
    _failures[ip] = recent
    return len(recent) >= LOCK_AFTER


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/login", response_class=HTMLResponse)
async def login_form(request: Request):
    if request.session.get("user") == settings.admin_username:
        return RedirectResponse("/", status_code=303)
    return render(request, "login.html", error=None)


@app.post("/login")
async def login(request: Request):
    form = await request.form()
    ip = _client_ip(request)
    if _locked(ip):
        return render(request, "login.html",
                      error="Zu viele Fehlversuche – bitte 15 Minuten warten.")
    username = str(form.get("username", ""))
    password = str(form.get("password", ""))
    user_ok = hmac.compare_digest(username.encode(), settings.admin_username.encode())
    pw_ok = await run_in_threadpool(verify_password, password, settings.admin_password_hash)
    if not (user_ok and pw_ok):
        _failures.setdefault(ip, []).append(time.time())
        log.warning("Fehlgeschlagene Anmeldung von %s", ip)
        await asyncio.sleep(1)
        return render(request, "login.html", error="Benutzername oder Passwort falsch.")
    _failures.pop(ip, None)
    request.session.clear()
    request.session.update(user=settings.admin_username, csrf=secrets.token_urlsafe(32))
    return RedirectResponse("/", status_code=303)


@app.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


# --- Dashboard ----------------------------------------------------------------------

def status_payload() -> dict[str, Any]:
    cfg = load_config()
    runs = db.list_runs(1)
    last = runs[0] if runs else None
    return {
        "running": scheduler.running,
        "current_run_id": scheduler.current_run_id,
        "enabled": bool(cfg["sync"]["enabled"]),
        "interval_minutes": cfg["sync"]["interval_minutes"],
        "next_run": fmt_dt(scheduler.next_run) if scheduler.next_run and cfg["sync"]["enabled"] else None,
        "last_run_id": last["id"] if last else None,
        "last_status": last["status"] if last else None,
        "managed_contacts": db.count_mappings(),
    }


@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    require_user(request)
    cfg = load_config()
    return render(
        request, "dashboard.html",
        status=status_payload(), runs=db.list_runs(50), warnings=cfg.get("_warnings", []),
        target=cfg["sync"].get("target", "csv"), export=export_info(),
        source_mode=cfg["superoffice"].get("source_mode"),
        exchange_enabled=bool(cfg["exchange"].get("enabled")),
        flash=request.session.pop("flash", None),
    )


@app.get("/export/{name}")
async def export_download(request: Request, name: str):
    require_user(request)
    path = export_file(name)
    if not path:
        raise HTTPException(404, "Datei nicht gefunden – bitte zuerst eine Importdatei erzeugen")
    return FileResponse(path, media_type="text/csv; charset=utf-8", filename=name,
                        headers={"Cache-Control": "no-store"})


@app.get("/api/status")
async def api_status(request: Request):
    require_user(request)
    return status_payload()


@app.post("/sync/run")
async def sync_run(request: Request):
    require_user(request)
    form = await request.form()
    check_csrf(request, form.get("csrf"))
    dry = form.get("dry_run") == "1"
    full = form.get("full") == "1"
    if scheduler.trigger(dry_run=dry, full=full):
        request.session["flash"] = ("ok", "Testlauf gestartet." if dry else
                                    "Vollabgleich gestartet." if full else "Synchronisation gestartet.")
    else:
        request.session["flash"] = ("warn", "Es läuft bereits eine Synchronisation.")
    return RedirectResponse("/", status_code=303)


@app.get("/runs/{run_id}", response_class=HTMLResponse)
async def run_detail(request: Request, run_id: int):
    require_user(request)
    run = db.get_run(run_id)
    if not run:
        raise HTTPException(404, "Lauf nicht gefunden")
    return render(request, "run.html", run=run)


# --- Konfiguration ---------------------------------------------------------------------

def _redirect_uri(request: Request, cfg: dict[str, Any]) -> str:
    return cfg["superoffice"].get("redirect_uri") or str(request.url_for("oauth_callback"))


def _config_view(request: Request, cfg: dict[str, Any], **extra: Any) -> HTMLResponse:
    secret_set = {f"{s}_{k}": bool(cfg[s].get(k)) for s, k in SECRET_FIELDS}
    return render(
        request, "config.html", cfg=cfg, secret_set=secret_set, fields=MAPPING_FIELDS,
        default_redirect=str(request.url_for("oauth_callback")), managed=db.count_mappings(),
        presets={m: preset(m) for m in ("selection", "archive")},
        webhook_target=_webhook_target(cfg), exchange_fields=EXCHANGE_FIELDS,
        webhook_last=db.get_state("last_webhook_at"), webhook_last_event=db.get_state("last_webhook_event"),
        full_last=db.get_state("last_full_at"), source_last=db.get_state("last_source_at"),
        flash=extra.pop("flash", None) or request.session.pop("flash", None), **extra,
    )


@app.get("/config", response_class=HTMLResponse)
async def config_form(request: Request):
    require_user(request)
    return _config_view(request, load_config())


def _int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        return max(lo, min(hi, int(str(value).strip())))
    except (TypeError, ValueError):
        return default


@app.post("/config", response_class=HTMLResponse)
async def config_save(request: Request):
    require_user(request)
    form = await request.form()
    check_csrf(request, form.get("csrf"))
    old = load_config()
    cfg = copy.deepcopy(old)
    f = lambda name: str(form.get(name, "")).strip()  # noqa: E731
    on = lambda name: form.get(name) == "on"  # noqa: E731

    s = cfg["sync"]
    s["target"] = f("sync_target") if f("sync_target") in ("csv", "api") else "csv"
    s["csv_split"] = on("sync_csv_split")
    # deaktiviertes Feld wird vom Browser nicht gesendet -> bisherigen Wert behalten
    s["csv_part_size"] = _int(form.get("sync_csv_part_size", s.get("csv_part_size", 500)), 500, 10, 100000)
    s["enabled"] = on("sync_enabled")
    s["interval_minutes"] = _int(f("sync_interval_minutes"), 60, 5, 10080)
    s["delete_removed"] = on("sync_delete_removed")
    s["max_delete_percent"] = _int(f("sync_max_delete_percent"), 30, 0, 100)
    s["normalize_numbers"] = on("sync_normalize_numbers")
    s["normalize_emails"] = on("sync_normalize_emails")
    s["skip_without_number"] = on("sync_skip_without_number")
    s["incremental"] = on("sync_incremental")
    s["full_sync_hours"] = _int(f("sync_full_sync_hours"), 24, 1, 720)

    cfg["logging"]["max_mb"], cfg["logging"]["files"] = logsetup.clamp(f("logging_max_mb"), f("logging_files"))

    wh = cfg["webhook"]
    wh["public_url"] = f("webhook_public_url").rstrip("/")
    wh["delay_seconds"] = _int(f("webhook_delay_seconds"), 60, 5, 3600)

    so = cfg["superoffice"]
    for key in ("environment", "tenant", "webapi_url", "auth_mode", "client_id", "redirect_uri",
                "source_mode", "selection_id", "archive_provider", "archive_filter", "key_column"):
        so[key] = f(f"superoffice_{key}")
    so["page_size"] = clamp_page_size(f("superoffice_page_size") or PAGE_SIZE_DEFAULT)
    cfg["file"]["key_column"] = f("file_key_column")
    raw_cols = str(form.get("superoffice_columns", "")).replace("\n", ",")
    so["columns"] = [c.strip() for c in raw_cols.split(",") if c.strip()]
    so["updated_columns"] = [c.strip() for c in f("superoffice_updated_columns").split(",") if c.strip()]

    t = cfg["threecx"]
    t["base_url"] = f("threecx_base_url").rstrip("/")
    t["client_id"] = f("threecx_client_id")
    t["verify_tls"] = on("threecx_verify_tls")

    ex = cfg["exchange"]
    ex["enabled"] = on("exchange_enabled")
    ex["use_default_folder"] = on("exchange_use_default_folder")
    for key in ("tenant_id", "client_id", "mailbox"):
        ex[key] = f(f"exchange_{key}")
    # deaktiviertes Feld (Standardordner gewählt) wird nicht gesendet -> bisherigen Namen behalten
    ex["folder"] = str(form.get("exchange_folder", ex.get("folder", ""))).strip().strip("/\\ ")

    for section, key in SECRET_FIELDS:
        name = f"{section}_{key}"
        value = str(form.get(name, "")).strip()
        if on(f"{name}_clear"):
            cfg[section][key] = ""
        elif value:
            cfg[section][key] = value

    fields = form.getlist("map_field")
    tmpls = form.getlist("map_template")
    cfg["mapping"] = [
        {"field": str(a).strip(), "template": str(b).strip()}
        for a, b in zip(fields, tmpls) if str(a).strip() and str(b).strip()
    ]

    errors = []
    if so["environment"] not in ("online", "sod", "stage"):
        errors.append("Ungültige SuperOffice-Umgebung")
    if so["auth_mode"] not in ("system_user", "refresh_token"):
        errors.append("Ungültiger Anmeldemodus")
    if so["source_mode"] not in ("selection", "archive", "file"):
        errors.append("Ungültige Datenquelle")
    if so["source_mode"] == "selection" and so["selection_id"] and not so["selection_id"].isdigit():
        errors.append("Die Selektions-ID muss eine Zahl sein")
    if so["source_mode"] != "file" and not so["key_column"]:
        errors.append("Die Schlüsselspalte darf nicht leer sein")
    if not cfg["mapping"]:
        errors.append("Mindestens eine Feldzuordnung ist erforderlich")
    if t["base_url"] and not t["base_url"].startswith(("http://", "https://")):
        errors.append("Die 3CX-URL muss mit https:// beginnen")
    if wh["public_url"] and not wh["public_url"].startswith("https://"):
        errors.append("Die öffentliche URL für Webhooks muss mit https:// beginnen")
    if any(not re.fullmatch(r"[A-Za-z0-9_/.]+", c) for c in so["updated_columns"]):
        errors.append("Ungültiger Spaltenname bei den Änderungsdatum-Spalten")
    errors += validate_exchange(ex)
    if ex["enabled"] and not ex["client_secret"]:
        errors.append("Exchange: Geheimer Clientschlüssel fehlt")
    if errors:
        cfg["_warnings"] = old.get("_warnings", [])
        return _config_view(request, cfg, flash=("err", " · ".join(errors)))

    if wh.get("webhook_id") and old["webhook"].get("public_url") != wh["public_url"]:
        request.session["flash"] = (
            "warn", "Gespeichert. Die öffentliche URL wurde geändert – bitte den Webhook neu registrieren.")
    elif old["superoffice"].get("key_column") != so["key_column"] and db.count_mappings():
        request.session["flash"] = (
            "warn",
            "Gespeichert. Achtung: Die Schlüsselspalte wurde geändert – bestehende Zuordnungen "
            "passen evtl. nicht mehr (Kontakte würden neu angelegt bzw. gelöscht).",
        )
    else:
        request.session["flash"] = ("ok", "Konfiguration gespeichert.")
    save_config(cfg)
    logsetup.configure_file(cfg["logging"]["max_mb"], cfg["logging"]["files"])
    scheduler.wake()
    return RedirectResponse("/config", status_code=303)


# --- Verbindungstests ----------------------------------------------------------------------

@app.post("/api/test/superoffice")
async def test_superoffice(request: Request):
    require_user(request)
    check_csrf(request, request.headers.get("X-CSRF-Token"))
    cfg = load_config()
    try:
        rows, _, desc = await load_source(cfg, max_rows=10)
    except (SuperOfficeError, ImportError_) as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{exc.__class__.__name__}: {exc}"}
    columns: list[str] = []
    for r in rows:
        for k in r:
            if k not in columns:
                columns.append(k)
    # Angeforderte Spalten, die SuperOffice nicht geliefert hat (unbekannter Spaltenname)
    missing: list[str] = []
    if rows and cfg["superoffice"].get("source_mode") != "file":
        lowered = {c.lower() for c in columns} | {c.lower().replace("_", "/") for c in columns} \
            | {c.lower().replace(".", "/") for c in columns}
        missing = [c for c in cfg["superoffice"].get("columns", []) if c.strip().lower() not in lowered]
    preview = [build_contact(r, cfg["mapping"], cfg["sync"]["normalize_numbers"], cfg["sync"]["normalize_emails"])
               for r in rows]
    return {"ok": True, "source": desc, "count": len(rows), "missing": missing,
            "columns": columns, "rows": rows, "preview": preview}


# --- Webhooks (SuperOffice benachrichtigt über Änderungen statt Abfrage nach Zeitplan) -----------

def _webhook_target(cfg: dict[str, Any]) -> str:
    base = (cfg["webhook"].get("public_url") or "").rstrip("/")
    return f"{base}{WEBHOOK_PATH}" if base else ""


_webhook_rejected: dict[str, float] = {}


@app.post(WEBHOOK_PATH)
async def webhook_receive(request: Request):
    """Empfängt Ereignisse von SuperOffice. Ohne gültige Signatur wird nichts ausgelöst."""
    cfg = load_config()
    secret_ = cfg["webhook"].get("secret") or ""
    if not secret_:
        raise HTTPException(404)
    if int(request.headers.get("content-length") or 0) > WEBHOOK_MAX_BYTES:
        raise HTTPException(413)
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > WEBHOOK_MAX_BYTES:
            raise HTTPException(413)
    signature = request.headers.get("X-SuperOffice-Signature", "")
    if not signature or not hmac.compare_digest(signature, webhook_signature(secret_, body)):
        ip = _client_ip(request)
        if time.time() - _webhook_rejected.get(ip, 0) > 600:
            _webhook_rejected[ip] = time.time()
            log.warning("Webhook mit ungültiger Signatur von %s abgewiesen", ip)
        raise HTTPException(401)
    try:
        data = json.loads(body or b"{}")
    except ValueError:
        raise HTTPException(400) from None
    event = str(data.get("Event") or request.headers.get("X-SuperOffice-Event") or "")
    if event.lower() == "test" or request.headers.get("X-Hook-Test"):
        return {"ok": True}  # Prüfaufruf von SuperOffice bei der Registrierung
    tenant = (cfg["superoffice"].get("tenant") or "").strip().lower()
    ctx = str(data.get("ContextIdentifier") or "").strip().lower()
    if tenant and ctx and ctx != tenant:
        log.warning("Webhook für fremden Mandanten %s ignoriert", ctx)
        return {"ok": True}
    if event in WEBHOOK_EVENTS and cfg["webhook"].get("enabled"):
        db.set_state(last_webhook_at=db.now_iso(), last_webhook_event=f"{event} {data.get('PrimaryKey', '')}".strip())
        scheduler.notify_change(int(cfg["webhook"].get("delay_seconds") or 60))
    return {"ok": True}


def _so_client(cfg: dict[str, Any]) -> SuperOfficeClient:
    from .config import update_secret
    return SuperOfficeClient(cfg["superoffice"],
                             on_new_refresh_token=lambda t: update_secret("superoffice", "refresh_token", t))


@app.post("/webhook/register")
async def webhook_register(request: Request):
    require_user(request)
    form = await request.form()
    check_csrf(request, form.get("csrf"))
    cfg = load_config()
    wh = cfg["webhook"]
    target = _webhook_target(cfg)
    if not target:
        request.session["flash"] = ("err", "Bitte zuerst die öffentliche URL eintragen und speichern.")
        return RedirectResponse("/config#webhook", status_code=303)
    so = _so_client(cfg)
    if wh.get("webhook_id"):  # alten Webhook ersetzen
        try:
            await so.delete_webhook(wh["webhook_id"])
        except (SuperOfficeError, ValueError) as exc:
            log.warning("Alter Webhook %s konnte nicht gelöscht werden: %s", wh["webhook_id"], exc)
    # Secret vorab speichern: SuperOffice schickt bei der Registrierung sofort ein signiertes Test-Ereignis
    wh.update(secret=secrets.token_urlsafe(32), webhook_id="", enabled=False)
    save_config(cfg)
    try:
        data = await so.create_webhook("3CX-Telefonbuch-Sync", target, wh["secret"])
    except Exception as exc:  # noqa: BLE001
        wh["secret"] = ""
        save_config(cfg)
        request.session["flash"] = ("err", f"Webhook konnte nicht registriert werden: {exc}")
        return RedirectResponse("/config#webhook", status_code=303)
    wh.update(webhook_id=str(data.get("WebhookId") or data.get("webhookId")), enabled=True)
    save_config(cfg)
    request.session["flash"] = ("ok", f"Webhook registriert (ID {wh['webhook_id']}). Änderungen in SuperOffice "
                                      "lösen jetzt automatisch einen Abgleich aus.")
    return RedirectResponse("/config#webhook", status_code=303)


@app.post("/webhook/unregister")
async def webhook_unregister(request: Request):
    require_user(request)
    form = await request.form()
    check_csrf(request, form.get("csrf"))
    cfg = load_config()
    wh = cfg["webhook"]
    msg = ("ok", "Webhook entfernt.")
    if wh.get("webhook_id"):
        try:
            await _so_client(cfg).delete_webhook(wh["webhook_id"])
        except (SuperOfficeError, ValueError) as exc:
            msg = ("warn", f"Lokal deaktiviert, in SuperOffice aber nicht gelöscht ({exc}) – "
                           "ggf. unter Einstellungen und Verwaltung → Webhooks entfernen.")
    wh.update(secret="", webhook_id="", enabled=False)
    save_config(cfg)
    request.session["flash"] = msg
    return RedirectResponse("/config#webhook", status_code=303)


@app.post("/api/test/webhook")
async def test_webhook(request: Request):
    require_user(request)
    check_csrf(request, request.headers.get("X-CSRF-Token"))
    cfg = load_config()
    wh = cfg["webhook"]
    if not wh.get("webhook_id"):
        return {"ok": False, "error": "Es ist kein Webhook registriert."}
    try:
        data = await _so_client(cfg).get_webhook(wh["webhook_id"])
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}
    g = lambda k: data.get(k, data.get(k[0].lower() + k[1:]))  # noqa: E731
    state = g("State")
    return {"ok": True, "state": WEBHOOK_STATES.get(state, str(state)), "active": state in (1, "Active"),
            "target": g("TargetUrl"), "events": g("Events") or [], "calls": g("TotalCalls"),
            "errors": g("TotalErrors"), "consecutive": g("ConsecutiveErrors"), "last_error": g("LastError"),
            "last_received": fmt_dt(db.get_state("last_webhook_at")) if db.get_state("last_webhook_at") else "–",
            "last_event": db.get_state("last_webhook_event")}


# --- Datei-Import ----------------------------------------------------------------------------

@app.get("/import", response_class=HTMLResponse)
async def import_page(request: Request):
    require_user(request)
    cfg = load_config()
    headers: list[str] = []
    rows: list[dict[str, str]] = []
    error = None
    path = current_file()
    if path:
        try:
            headers, rows = await run_in_threadpool(read_rows, path)
        except Exception as exc:  # noqa: BLE001
            error = str(exc)
    sample = rows[:10]
    preview = [build_contact(r, cfg["mapping"], cfg["sync"]["normalize_numbers"], cfg["sync"]["normalize_emails"])
               for r in sample]
    preview_fields = [m["field"] for m in cfg["mapping"]]
    return render(
        request, "import.html", cfg=cfg, has_file=bool(path), headers=headers, total=len(rows),
        sample=sample, preview=preview, preview_fields=preview_fields, error=error,
        flash=request.session.pop("flash", None),
    )


@app.post("/import")
async def import_upload(request: Request):
    require_user(request)
    form = await request.form()
    check_csrf(request, form.get("csrf"))
    upload = form.get("file")
    if not isinstance(upload, StarletteUploadFile) or not upload.filename:
        request.session["flash"] = ("err", "Bitte eine Datei auswählen.")
        return RedirectResponse("/import", status_code=303)
    content = await upload.read(MAX_BYTES + 1)
    try:
        _, headers, rows = await run_in_threadpool(store_upload, upload.filename, content)
    except ImportError_ as exc:
        request.session["flash"] = ("err", str(exc))
        return RedirectResponse("/import", status_code=303)
    except Exception as exc:  # noqa: BLE001
        log.exception("Import fehlgeschlagen")
        request.session["flash"] = ("err", f"Datei konnte nicht gelesen werden: {exc}")
        return RedirectResponse("/import", status_code=303)

    cfg = load_config()
    cfg["file"].update(filename=upload.filename, uploaded_at=db.now_iso(), rows=len(rows))
    notes = [f"„{upload.filename}“ mit {len(rows)} Datensätzen hochgeladen."]
    if form.get("use_as_source") == "on":
        cfg["superoffice"]["source_mode"] = "file"
    if form.get("suggest_mapping") == "on":
        mapping = suggest_mapping(headers)
        if mapping:
            cfg["mapping"] = mapping
            cfg["file"]["key_column"] = guess_key(headers)
            notes.append(f"Feldzuordnung vorgeschlagen ({len(mapping)} Felder) – bitte Vorschau prüfen.")
        else:
            notes.append("Keine Spalten automatisch erkannt – bitte Zuordnung in der Konfiguration pflegen.")
    save_config(cfg)
    if form.get("sync_now") == "on" and cfg["superoffice"]["source_mode"] == "file":
        if scheduler.trigger():
            notes.append("Synchronisation gestartet.")
        else:
            notes.append("Es läuft bereits eine Synchronisation.")
    scheduler.wake()
    request.session["flash"] = ("ok", " ".join(notes))
    return RedirectResponse("/import", status_code=303)


# --- Zugriffsliste ----------------------------------------------------------------------------

def _access_view(request: Request, enabled: bool, rows: list[dict], problems: list[str] | None = None,
                 status_code: int = 200) -> HTMLResponse:
    ip = _client_ip(request)
    ok, hit = access.check(ip)
    resp = render(
        request, "access.html", enabled=enabled, rows=rows, problems=problems or [],
        file_problems=access.problems, path=str(access.path.resolve()), my_ip=ip, my_ok=ok,
        my_entry=hit.value if hit else None, active=access.active, refresh=acc.DNS_REFRESH,
        flash=request.session.pop("flash", None),
    )
    resp.status_code = status_code
    return resp


@app.get("/access", response_class=HTMLResponse)
async def access_page(request: Request):
    require_user(request)
    return await run_in_threadpool(_access_view, request, access.enabled, access.status())


@app.post("/access", response_class=HTMLResponse)
async def access_save(request: Request):
    require_user(request)
    form = await request.form()
    check_csrf(request, form.get("csrf"))
    enabled = form.get("enabled") == "on"
    entries: list[acc.Entry] = []
    problems: list[str] = []
    rows: list[dict] = []
    for value, note in zip(form.getlist("acc_value"), form.getlist("acc_note")):
        value, note = str(value).strip(), str(note).replace("#", "").strip()
        if not value:
            continue
        rows.append({"value": value, "note": note, "dns": False, "ips": [], "error": None, "age": None})
        e, err = acc.parse_entry(value, note)
        if err:
            problems.append(err)
        elif e and all(x.value != e.value for x in entries):
            entries.append(e)
    me = _client_ip(request)
    if not problems and not await run_in_threadpool(access.would_allow, enabled, entries, me):
        problems.append(f"Ihre aktuelle Adresse {me} ist nicht in der Liste enthalten – Sie würden sich aussperren. "
                        "Fügen Sie sie hinzu („+ Meine Adresse“) oder einen DNS-Namen, der darauf auflöst.")
    if problems:
        return await run_in_threadpool(_access_view, request, enabled, rows, problems, 400)
    await run_in_threadpool(access.save, enabled, entries)
    log.info("Zugriffsliste geändert: %s, %d Einträge (%s)", "aktiv" if enabled and entries else "aus",
             len(entries), ", ".join(e.value for e in entries) or "-")
    request.session["flash"] = ("ok", "Zugriffsliste gespeichert." + (
        "" if enabled and entries else " Sie ist nicht aktiv (ausgeschaltet oder leer)."))
    return RedirectResponse("/access", status_code=303)


@app.post("/access/refresh")
async def access_refresh(request: Request):
    require_user(request)
    form = await request.form()
    check_csrf(request, form.get("csrf"))
    await run_in_threadpool(access.refresh_dns)
    request.session["flash"] = ("ok", "DNS-Namen neu aufgelöst.")
    return RedirectResponse("/access", status_code=303)


@app.post("/maintenance/purge")
async def purge(request: Request):
    require_user(request)
    form = await request.form()
    check_csrf(request, form.get("csrf"))
    if form.get("confirm", "").strip().upper() != "LÖSCHEN":
        request.session["flash"] = ("err", "Bitte zur Bestätigung LÖSCHEN eintippen.")
        return RedirectResponse("/config#wartung", status_code=303)
    if scheduler.trigger(purge=True):
        request.session["flash"] = ("ok", "Bereinigung gestartet – Fortschritt in der Übersicht.")
        return RedirectResponse("/", status_code=303)
    request.session["flash"] = ("warn", "Es läuft bereits eine Synchronisation.")
    return RedirectResponse("/config#wartung", status_code=303)


@app.post("/api/test/3cx")
async def test_3cx(request: Request):
    require_user(request)
    check_csrf(request, request.headers.get("X-CSRF-Token"))
    cfg = load_config()
    try:
        async with ThreeCXClient(cfg["threecx"]) as tcx:
            ids = await tcx.list_contact_ids()
    except ThreeCXError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{exc.__class__.__name__}: {exc}"}
    return {"ok": True, "contacts": len(ids)}


@app.post("/api/test/exchange")
async def test_exchange(request: Request):
    require_user(request)
    check_csrf(request, request.headers.get("X-CSRF-Token"))
    cfg = load_config()
    try:
        async with ExchangeClient(cfg["exchange"]) as ex:
            exists = await ex.ensure_folder(create=False)
            items = await ex.list_contacts() if exists else []
            folder = ex.where
    except ExchangeError as exc:
        return {"ok": False, "error": str(exc)}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"{exc.__class__.__name__}: {exc}"}
    return {"ok": True, "mailbox": cfg["exchange"]["mailbox"], "folder": folder, "folder_exists": exists,
            "contacts": len(items), "managed": sum(1 for i in items if i["key"])}


# --- OAuth (nur Modus "refresh_token") ------------------------------------------------------

@app.get("/oauth/start")
async def oauth_start(request: Request):
    require_user(request)
    cfg = load_config()
    so = cfg["superoffice"]
    if not so.get("client_id") or not so.get("client_secret"):
        request.session["flash"] = ("err", "Bitte zuerst Client-ID und Client-Secret speichern.")
        return RedirectResponse("/config#superoffice", status_code=303)
    state = new_state()
    request.session["oauth_state"] = state
    return RedirectResponse(authorize_url(so, _redirect_uri(request, cfg), state), status_code=303)


@app.get("/oauth/callback", name="oauth_callback")
async def oauth_callback(request: Request):
    require_user(request)
    params = request.query_params
    expected = request.session.pop("oauth_state", None)
    if not expected or not hmac.compare_digest(params.get("state", ""), expected):
        request.session["flash"] = ("err", "OAuth: ungültiger state – bitte erneut versuchen.")
        return RedirectResponse("/config#superoffice", status_code=303)
    if params.get("error"):
        request.session["flash"] = ("err", f"OAuth abgelehnt: {params.get('error')}")
        return RedirectResponse("/config#superoffice", status_code=303)
    cfg = load_config()
    try:
        tokens = await exchange_code(cfg["superoffice"], params.get("code", ""),
                                     _redirect_uri(request, cfg))
    except SuperOfficeError as exc:
        request.session["flash"] = ("err", str(exc))
        return RedirectResponse("/config#superoffice", status_code=303)
    so = cfg["superoffice"]
    claims: dict[str, Any] = {}
    if tokens.get("id_token"):
        try:
            claims = jwt_claims(tokens["id_token"])
        except SuperOfficeError:
            claims = {}
    saved = []
    ctx = claims.get(CLAIM_CTX)
    if ctx and not so.get("tenant"):
        so["tenant"] = str(ctx)
        saved.append(f"Mandant {ctx}")
    system_token = claims.get(CLAIM_SYSTEM_TOKEN)
    if system_token:
        so["system_user_token"] = str(system_token)
        saved.append("System User Token")
    if tokens.get("refresh_token"):
        so["refresh_token"] = tokens["refresh_token"]
        saved.append("Refresh Token")

    if so["auth_mode"] == "system_user" and not system_token:
        save_config(cfg)
        request.session["flash"] = (
            "err",
            "Angemeldet, aber SuperOffice hat keinen System User Token geliefert. Ist die Anwendung "
            "als Server-zu-Server-Anwendung freigeschaltet und wurde mit einem Administrator angemeldet?",
        )
        return RedirectResponse("/config#superoffice", status_code=303)
    if so["auth_mode"] == "refresh_token" and not tokens.get("refresh_token"):
        request.session["flash"] = ("err", "SuperOffice hat kein Refresh Token geliefert.")
        return RedirectResponse("/config#superoffice", status_code=303)
    save_config(cfg)
    request.session["flash"] = ("ok", "Mit SuperOffice verbunden – gespeichert: " + ", ".join(saved) + ".")
    return RedirectResponse("/config#superoffice", status_code=303)
