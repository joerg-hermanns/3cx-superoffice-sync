"""SuperOffice CRM Online – Authentifizierung und Abruf von Selektionen/Archiv-Listen."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable
from urllib.parse import urlencode, urljoin

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from .i18n import t

CLAIM_TICKET = "http://schemes.superoffice.net/identity/ticket"
CLAIM_WEBAPI = "http://schemes.superoffice.net/identity/webapi_url"
CLAIM_CTX = "http://schemes.superoffice.net/identity/ctx"
CLAIM_SYSTEM_TOKEN = "http://schemes.superoffice.net/identity/system_token"
TIMEOUT = httpx.Timeout(60.0, connect=15.0)
MAX_PAGES = 2000
PAGE_SIZE_DEFAULT, PAGE_SIZE_MIN, PAGE_SIZE_MAX = 1000, 250, 5000
# Für das Telefonbuch relevante Ereignisse. Für Änderungen an Selektionen selbst (Mitglied
# hinzugefügt/entfernt) bietet SuperOffice keine Webhook-Ereignisse – dafür bleibt der Zeitplan nötig.
WEBHOOK_EVENTS = ["person.created", "person.changed", "person.deleted",
                  "contact.changed", "contact.deleted"]
WEBHOOK_STATES = {0: "unknown", 1: "active", 2: "stopped", 3: "too many errors (disabled by SuperOffice)",
                  "Unknown": "unknown", "Active": "active", "Stopped": "stopped",
                  "TooManyErrors": "too many errors (disabled by SuperOffice)"}


def webhook_signature(secret: str, body: bytes) -> str:
    """X-SuperOffice-Signature: Base64(HMAC-SHA256(secret, roher Request-Body))."""
    return base64.b64encode(hmac.new(secret.encode(), body, hashlib.sha256).digest()).decode()


def clamp_page_size(value: Any) -> int:
    """Seitengröße auf 250–5000 begrenzen (SuperOffice empfiehlt große Seiten, Standard 1000)."""
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = PAGE_SIZE_DEFAULT
    return max(PAGE_SIZE_MIN, min(n, PAGE_SIZE_MAX))


class SuperOfficeError(Exception):
    pass


# --- Hilfsfunktionen -----------------------------------------------------------

def load_private_key(text: str) -> rsa.RSAPrivateKey:
    """Akzeptiert PEM oder das von SuperOffice ausgelieferte XML-Format (<RSAKeyValue>)."""
    text = (text or "").strip()
    if not text:
        raise SuperOfficeError(t("No private key configured"))
    if text.startswith("<"):
        try:
            root = ET.fromstring(text)

            def num(tag: str) -> int:
                value = root.findtext(tag)
                if not value:
                    raise SuperOfficeError(t("Private key (XML): element <{tag}> is missing", tag=tag))
                return int.from_bytes(base64.b64decode(value.strip()), "big")

            public = rsa.RSAPublicNumbers(num("Exponent"), num("Modulus"))
            private = rsa.RSAPrivateNumbers(
                p=num("P"), q=num("Q"), d=num("D"),
                dmp1=num("DP"), dmq1=num("DQ"), iqmp=num("InverseQ"),
                public_numbers=public,
            )
            return private.private_key()
        except ET.ParseError as exc:
            raise SuperOfficeError(t("Private key (XML) invalid: {exc}", exc=exc)) from exc
    try:
        key = serialization.load_pem_private_key(text.encode(), password=None)
    except Exception as exc:
        raise SuperOfficeError(t("Private key (PEM) invalid: {exc}", exc=exc)) from exc
    if not isinstance(key, rsa.RSAPrivateKey):
        raise SuperOfficeError(t("Private key is not an RSA key"))
    return key


def jwt_claims(token: str) -> dict[str, Any]:
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except Exception as exc:
        raise SuperOfficeError(t("Could not read the token from SuperOffice")) from exc


def normalize_api_base(url: str) -> str:
    """Liefert eine URL der Form https://host/CustXXXX/api/"""
    base = url.strip().rstrip("/")
    if base.lower().endswith("/v1"):
        base = base[:-3]
    if not base.lower().endswith("/api"):
        base += "/api"
    return base + "/"


def login_host(cfg: dict[str, Any]) -> str:
    env = (cfg.get("environment") or "online").strip().lower()
    return f"https://{env}.superoffice.com"


def authorize_url(cfg: dict[str, Any], redirect_uri: str, state: str) -> str:
    params = {
        "client_id": cfg["client_id"],
        "scope": "openid",
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "state": state,
    }
    return f"{login_host(cfg)}/login/common/oauth/authorize?{urlencode(params)}"


async def exchange_code(cfg: dict[str, Any], code: str, redirect_uri: str) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=TIMEOUT) as client:
        resp = await client.post(
            f"{login_host(cfg)}/login/common/oauth/tokens",
            data={
                "grant_type": "authorization_code",
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "code": code,
                "redirect_uri": redirect_uri,
            },
        )
    if resp.status_code != 200:
        raise SuperOfficeError(t("Token request failed ({status}): {detail}",
                                 status=resp.status_code, detail=resp.text[:300]))
    return resp.json()


def _clean_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):
        for k in ("DisplayValue", "displayValue", "Value", "value"):
            if k in value:
                return _clean_value(value[k])
        return ""
    text = str(value).strip()
    m = re.fullmatch(r"\[[A-Za-z]+:(.*)\]", text)  # Rohwerte wie [I:123]
    if m:
        text = m.group(1)
    return text


def get_column(row: dict[str, Any], name: str) -> str:
    """Tolerantes Lesen einer Spalte (Schreibweise, '/', '.', '_')."""
    if name in row:
        return _clean_value(row[name])
    wanted = {name.lower(), name.lower().replace("/", "."), name.lower().replace("/", "_")}
    for key, value in row.items():
        if key.lower() in wanted:
            return _clean_value(value)
    return ""


# --- Client ----------------------------------------------------------------------

class SuperOfficeClient:
    def __init__(
        self,
        cfg: dict[str, Any],
        on_new_refresh_token: Callable[[str], None] | None = None,
    ):
        self.cfg = cfg
        self.on_new_refresh_token = on_new_refresh_token
        self._headers: dict[str, str] | None = None
        self._expires = 0.0
        self.api_base: str | None = None

    # Authentifizierung ---------------------------------------------------------
    async def _authenticate(self, client: httpx.AsyncClient) -> None:
        cfg = self.cfg
        mode = cfg.get("auth_mode", "system_user")
        if not cfg.get("client_id") or not cfg.get("client_secret"):
            raise SuperOfficeError(t("Client ID and client secret of the SuperOffice application are missing"))

        if mode == "system_user":
            if not cfg.get("tenant"):
                raise SuperOfficeError(t("Tenant (context identifier, e.g. Cust12345) is missing"))
            if not cfg.get("system_user_token"):
                raise SuperOfficeError(t("System user token is missing"))
            key = load_private_key(cfg.get("private_key", ""))
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d%H%M")
            to_sign = f"{cfg['system_user_token']}.{stamp}"
            signature = key.sign(to_sign.encode(), padding.PKCS1v15(), hashes.SHA256())
            signed = f"{to_sign}.{base64.b64encode(signature).decode()}"
            resp = await client.post(
                f"{login_host(cfg)}/Login/api/PartnerSystemUser/Authenticate",
                json={
                    "SignedSystemToken": signed,
                    "ApplicationToken": cfg["client_secret"],
                    "ContextIdentifier": cfg["tenant"].strip(),
                    "ReturnTokenType": "JWT",
                },
                headers={"Accept": "application/json"},
            )
            if resp.status_code != 200:
                raise SuperOfficeError(
                    t("System user login failed ({status}): {detail}",
                      status=resp.status_code, detail=resp.text[:300])
                )
            data = resp.json()
            ok = data.get("IsSuccessful", data.get("isSuccessful"))
            token = data.get("Token") or data.get("token")
            if not ok or not token:
                msg = data.get("ErrorMessage") or data.get("errorMessage") or t("unknown error")
                raise SuperOfficeError(t("System user login rejected: {msg}", msg=msg))
            claims = jwt_claims(token)
            ticket = claims.get(CLAIM_TICKET)
            if not ticket:
                raise SuperOfficeError(t("Response contains no ticket"))
            self._headers = {
                "Authorization": f"SOTicket {ticket}",
                "SO-AppToken": cfg["client_secret"],
            }
            self._expires = time.time() + 50 * 60
            webapi = claims.get(CLAIM_WEBAPI)

        elif mode == "refresh_token":
            if not cfg.get("refresh_token"):
                raise SuperOfficeError(
                    t("No refresh token available – please run 'Connect to SuperOffice' in the web interface")
                )
            form = {
                "grant_type": "refresh_token",
                "client_id": cfg["client_id"],
                "client_secret": cfg["client_secret"],
                "refresh_token": cfg["refresh_token"],
            }
            if cfg.get("redirect_uri"):
                form["redirect_uri"] = cfg["redirect_uri"]
            resp = await client.post(f"{login_host(cfg)}/login/common/oauth/tokens", data=form)
            if resp.status_code != 200:
                raise SuperOfficeError(
                    t("Token refresh failed ({status}): {detail}",
                      status=resp.status_code, detail=resp.text[:300])
                )
            data = resp.json()
            access = data.get("access_token")
            if not access:
                raise SuperOfficeError(t("Response contains no access_token"))
            new_refresh = data.get("refresh_token")
            if new_refresh and new_refresh != cfg["refresh_token"]:
                cfg["refresh_token"] = new_refresh
                if self.on_new_refresh_token:
                    self.on_new_refresh_token(new_refresh)
            self._headers = {"Authorization": f"Bearer {access}"}
            self._expires = time.time() + max(60, int(data.get("expires_in", 3600)) - 120)
            webapi = None
            if data.get("id_token"):
                webapi = jwt_claims(data["id_token"]).get(CLAIM_WEBAPI)
        else:
            raise SuperOfficeError(t("Unknown authentication mode: {mode}", mode=mode))

        if cfg.get("webapi_url"):
            self.api_base = normalize_api_base(cfg["webapi_url"])
        elif webapi:
            self.api_base = normalize_api_base(webapi)
        elif cfg.get("tenant"):
            self.api_base = normalize_api_base(f"{login_host(cfg)}/{cfg['tenant'].strip()}")
        else:
            raise SuperOfficeError(t("Could not determine the Web API URL (specify the tenant)"))

    async def _request(self, client: httpx.AsyncClient, method: str, url: str,
                       params: dict | None = None, json_body: Any = None) -> Any:
        for attempt in range(2):
            if self._headers is None or time.time() >= self._expires:
                await self._authenticate(client)
            assert self._headers is not None and self.api_base is not None
            full = url if url.startswith("http") else urljoin(self.api_base, url)
            resp = await client.request(
                method, full, params=params, json=json_body,
                headers={**self._headers, "Accept": "application/json", "Accept-Language": "de"},
            )
            if resp.status_code == 401 and attempt == 0:
                self._headers = None
                continue
            if resp.status_code not in (200, 201, 204):
                raise SuperOfficeError(f"{method} {full} -> {resp.status_code}: {resp.text[:400]}")
            if resp.status_code == 204 or not resp.content:
                return None
            try:
                return resp.json()
            except ValueError as exc:
                raise SuperOfficeError(t("Invalid response from {url}: {detail}", url=full, detail=resp.text[:200])) from exc
        raise SuperOfficeError(t("Login to SuperOffice failed (401)"))

    async def _get(self, client: httpx.AsyncClient, url: str, params: dict | None = None) -> Any:
        return await self._request(client, "GET", url, params=params)

    # Webhooks ------------------------------------------------------------------------
    async def create_webhook(self, name: str, target_url: str, secret: str) -> dict[str, Any]:
        """Registriert einen Webhook. SuperOffice schickt dabei ein Test-Ereignis an target_url
        und lehnt die Registrierung ab, wenn das nicht mit 200 beantwortet wird."""
        body = {"Name": name, "Events": WEBHOOK_EVENTS, "TargetUrl": target_url, "Secret": secret,
                "State": "Active", "Type": "webhook",
                "Description": "Benachrichtigt den 3CX-Telefonbuch-Abgleich über geänderte Personen/Firmen"}
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            data = await self._request(client, "POST", "v1/Webhook", json_body=body)
        if not isinstance(data, dict) or not (data.get("WebhookId") or data.get("webhookId")):
            raise SuperOfficeError(t("SuperOffice did not return a webhook ID"))
        return data

    async def get_webhook(self, webhook_id: str) -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            return await self._request(client, "GET", f"v1/Webhook/{int(webhook_id)}") or {}

    async def delete_webhook(self, webhook_id: str) -> None:
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            await self._request(client, "DELETE", f"v1/Webhook/{int(webhook_id)}")

    # Datenabruf ---------------------------------------------------------------------
    async def fetch_rows(
        self,
        log: Callable[[str], Awaitable[None] | None] | None = None,
        max_rows: int | None = None,
        columns: list[str] | None = None,
        extra_filter: str = "",
    ) -> list[dict[str, Any]]:
        """Liest alle Zeilen der Selektion bzw. Archiv-Abfrage.

        Nach Empfehlung von SuperOffice: sortiert nach dem Primärschlüssel ($orderby) und
        seitenweise mit $top/$skip (250–5000 Datensätze je Seite, Standard 1000).
        columns: abweichende Spaltenliste (z. B. nur Schlüssel + Änderungsdatum);
        extra_filter: zusätzliche $filter-Bedingung (z. B. nur geänderte Datensätze)."""
        cfg = self.cfg
        key_col = (cfg.get("key_column") or "personId").strip()
        cols = [c.strip() for c in (columns if columns is not None else cfg.get("columns", [])) if c.strip()]
        if key_col not in cols:
            cols.insert(0, key_col)
        page_size = clamp_page_size(cfg.get("page_size"))
        if max_rows:
            page_size = min(page_size, max_rows)
        mode = cfg.get("source_mode", "selection")

        filters: list[str] = []
        if mode == "selection":
            sid = str(cfg.get("selection_id", "")).strip()
            if not sid.isdigit():
                raise SuperOfficeError(t("Selection ID is missing or invalid"))
            path = f"v1/Selection/{sid}/Members"
        elif mode == "archive":
            provider = (cfg.get("archive_provider") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_]+", provider):
                raise SuperOfficeError(t("Archive provider is missing or invalid"))
            path = f"v1/archive/{provider}"
            if (cfg.get("archive_filter") or "").strip():
                filters.append(cfg["archive_filter"].strip())
        else:
            raise SuperOfficeError(t("Unknown data source: {mode}", mode=mode))
        if extra_filter:
            filters.append(extra_filter)

        if mode == "selection":
            # Selection/{id}/Members kennt laut Doku weder $top/$skip noch $orderby – SuperOffice ignorierte $skip
            # und lieferte immer wieder dieselbe Seite. Geblättert wird dort über odata.nextLink in der Antwort.
            params: dict[str, Any] = {"$select": ",".join(cols), "$mode": "SLIM"}
            if max_rows:
                params["$top"] = max_rows  # nur für die Vorschau („Datenquelle testen“)
        else:
            params = {"$select": ",".join(cols), "$orderby": key_col, "$top": page_size, "$skip": 0}
        if filters:
            params["$filter"] = " and ".join(f"({x})" if len(filters) > 1 else x for x in filters)

        rows: list[dict[str, Any]] = []
        seen: set[str] = set()  # Inhalt jeder Zeile – erkennt Seiten, die SuperOffice doppelt liefert
        url, query = path, params
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            for page_no in range(1, MAX_PAGES + 1):
                data = await self._get(client, url, query)
                page = data.get("value") if isinstance(data, dict) else data
                if not isinstance(page, list):
                    raise SuperOfficeError(t("Response contains no 'value' list"))
                fresh = []
                for row in page:
                    sig = json.dumps(row, sort_keys=True, default=str)
                    if sig not in seen:
                        seen.add(sig)
                        fresh.append(row)
                if page and not fresh and mode == "selection":
                    # SuperOffice liefert bei Selektionen schon auf der ersten Seite alle Mitglieder (z. B. 1007),
                    # schickt aber trotzdem einen nextLink, der dieselben Datensätze erneut liefert -> fertig.
                    if log:
                        r = log(t("SuperOffice: the link to a further page returned only the {n} records already "
                                  "loaded – all records loaded.", n=len(rows)))
                        if r is not None:
                            await r
                    break
                if page and not fresh:
                    # Ohne diese Prüfung lief die Schleife bis MAX_PAGES weiter und sammelte immer dieselben
                    # Datensätze – der Lauf hing scheinbar ohne Fehlermeldung.
                    raise SuperOfficeError(t(
                        "SuperOffice returned the same {n} records again for page {page} – paging does not work "
                        "for this query. Please send the run log to the developer.", n=len(page), page=page_no))
                rows.extend(fresh)
                if log:
                    r = log(t("SuperOffice: {n} records loaded", n=len(rows)) if page_no == 1 else
                            t("SuperOffice: {n} records loaded (page {page})", n=len(rows), page=page_no))
                    if r is not None:
                        await r
                if max_rows and len(rows) >= max_rows:
                    return rows[:max_rows]
                next_link = isinstance(data, dict) and (data.get("odata.nextLink") or data.get("@odata.nextLink"))
                if mode == "selection":
                    # Nächste Seite genau so abrufen, wie SuperOffice sie vorgibt (enthält alle Parameter)
                    if not page or not next_link:
                        break
                    url, query = str(next_link), None
                    continue
                # Archiv: weiterblättern, solange volle Seiten kommen. Liefert der Server weniger als $top,
                # aber einen nextLink (serverseitige Obergrenze), wird um die tatsächliche Anzahl weitergeschoben.
                if not page or (len(page) < page_size and not next_link):
                    break
                params["$skip"] += len(page)
            else:
                raise SuperOfficeError(t("Too many pages – aborting"))
        return rows


def new_state() -> str:
    return secrets.token_urlsafe(24)
