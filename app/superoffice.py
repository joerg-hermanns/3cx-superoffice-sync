"""SuperOffice CRM Online – Authentifizierung und Abruf von Selektionen/Archiv-Listen."""
from __future__ import annotations

import base64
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

CLAIM_TICKET = "http://schemes.superoffice.net/identity/ticket"
CLAIM_WEBAPI = "http://schemes.superoffice.net/identity/webapi_url"
CLAIM_CTX = "http://schemes.superoffice.net/identity/ctx"
CLAIM_SYSTEM_TOKEN = "http://schemes.superoffice.net/identity/system_token"
TIMEOUT = httpx.Timeout(60.0, connect=15.0)
MAX_PAGES = 2000


class SuperOfficeError(Exception):
    pass


# --- Hilfsfunktionen -----------------------------------------------------------

def load_private_key(text: str) -> rsa.RSAPrivateKey:
    """Akzeptiert PEM oder das von SuperOffice ausgelieferte XML-Format (<RSAKeyValue>)."""
    text = (text or "").strip()
    if not text:
        raise SuperOfficeError("Kein Private Key konfiguriert")
    if text.startswith("<"):
        try:
            root = ET.fromstring(text)

            def num(tag: str) -> int:
                value = root.findtext(tag)
                if not value:
                    raise SuperOfficeError(f"Private Key (XML): Element <{tag}> fehlt")
                return int.from_bytes(base64.b64decode(value.strip()), "big")

            public = rsa.RSAPublicNumbers(num("Exponent"), num("Modulus"))
            private = rsa.RSAPrivateNumbers(
                p=num("P"), q=num("Q"), d=num("D"),
                dmp1=num("DP"), dmq1=num("DQ"), iqmp=num("InverseQ"),
                public_numbers=public,
            )
            return private.private_key()
        except ET.ParseError as exc:
            raise SuperOfficeError(f"Private Key (XML) ungültig: {exc}") from exc
    try:
        key = serialization.load_pem_private_key(text.encode(), password=None)
    except Exception as exc:
        raise SuperOfficeError(f"Private Key (PEM) ungültig: {exc}") from exc
    if not isinstance(key, rsa.RSAPrivateKey):
        raise SuperOfficeError("Private Key ist kein RSA-Schlüssel")
    return key


def jwt_claims(token: str) -> dict[str, Any]:
    try:
        payload = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except Exception as exc:
        raise SuperOfficeError("Token von SuperOffice konnte nicht gelesen werden") from exc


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
        raise SuperOfficeError(f"Token-Abruf fehlgeschlagen ({resp.status_code}): {resp.text[:300]}")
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
            raise SuperOfficeError("Client-ID und Client-Secret der SuperOffice-Anwendung fehlen")

        if mode == "system_user":
            if not cfg.get("tenant"):
                raise SuperOfficeError("Mandant (Context Identifier, z.B. Cust12345) fehlt")
            if not cfg.get("system_user_token"):
                raise SuperOfficeError("System User Token fehlt")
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
                    f"System-User-Anmeldung fehlgeschlagen ({resp.status_code}): {resp.text[:300]}"
                )
            data = resp.json()
            ok = data.get("IsSuccessful", data.get("isSuccessful"))
            token = data.get("Token") or data.get("token")
            if not ok or not token:
                msg = data.get("ErrorMessage") or data.get("errorMessage") or "unbekannter Fehler"
                raise SuperOfficeError(f"System-User-Anmeldung abgelehnt: {msg}")
            claims = jwt_claims(token)
            ticket = claims.get(CLAIM_TICKET)
            if not ticket:
                raise SuperOfficeError("Antwort enthält kein Ticket")
            self._headers = {
                "Authorization": f"SOTicket {ticket}",
                "SO-AppToken": cfg["client_secret"],
            }
            self._expires = time.time() + 50 * 60
            webapi = claims.get(CLAIM_WEBAPI)

        elif mode == "refresh_token":
            if not cfg.get("refresh_token"):
                raise SuperOfficeError(
                    "Kein Refresh Token vorhanden – bitte im Webinterface 'Mit SuperOffice verbinden' ausführen"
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
                    f"Token-Erneuerung fehlgeschlagen ({resp.status_code}): {resp.text[:300]}"
                )
            data = resp.json()
            access = data.get("access_token")
            if not access:
                raise SuperOfficeError("Antwort enthält kein access_token")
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
            raise SuperOfficeError(f"Unbekannter Anmeldemodus: {mode}")

        if cfg.get("webapi_url"):
            self.api_base = normalize_api_base(cfg["webapi_url"])
        elif webapi:
            self.api_base = normalize_api_base(webapi)
        elif cfg.get("tenant"):
            self.api_base = normalize_api_base(f"{login_host(cfg)}/{cfg['tenant'].strip()}")
        else:
            raise SuperOfficeError("Web-API-URL konnte nicht ermittelt werden (Mandant angeben)")

    async def _get(self, client: httpx.AsyncClient, url: str, params: dict | None = None) -> dict:
        for attempt in range(2):
            if self._headers is None or time.time() >= self._expires:
                await self._authenticate(client)
            assert self._headers is not None and self.api_base is not None
            full = url if url.startswith("http") else urljoin(self.api_base, url)
            resp = await client.get(
                full,
                params=params,
                headers={**self._headers, "Accept": "application/json", "Accept-Language": "de"},
            )
            if resp.status_code == 401 and attempt == 0:
                self._headers = None
                continue
            if resp.status_code != 200:
                raise SuperOfficeError(f"GET {full} -> {resp.status_code}: {resp.text[:400]}")
            try:
                return resp.json()
            except ValueError as exc:
                raise SuperOfficeError(f"Ungültige Antwort von {full}: {resp.text[:200]}") from exc
        raise SuperOfficeError("Anmeldung an SuperOffice fehlgeschlagen (401)")

    # Datenabruf ---------------------------------------------------------------------
    async def fetch_rows(
        self,
        log: Callable[[str], Awaitable[None] | None] | None = None,
        max_rows: int | None = None,
    ) -> list[dict[str, Any]]:
        cfg = self.cfg
        columns = [c.strip() for c in cfg.get("columns", []) if c.strip()]
        key_col = (cfg.get("key_column") or "personId").strip()
        if key_col not in columns:
            columns.insert(0, key_col)
        page_size = max(10, min(int(cfg.get("page_size") or 500), 2000))
        mode = cfg.get("source_mode", "selection")

        if mode == "selection":
            sid = str(cfg.get("selection_id", "")).strip()
            if not sid.isdigit():
                raise SuperOfficeError("Selektions-ID fehlt oder ist ungültig")
            path = f"v1/Selection/{sid}/Members"
            params: dict[str, Any] = {"$select": ",".join(columns), "$mode": "SLIM"}
            paged = False
        elif mode == "archive":
            provider = (cfg.get("archive_provider") or "").strip()
            if not re.fullmatch(r"[A-Za-z0-9_]+", provider):
                raise SuperOfficeError("Archiv-Provider fehlt oder ist ungültig")
            path = f"v1/archive/{provider}"
            params = {"$select": ",".join(columns), "$top": page_size, "$skip": 0}
            if (cfg.get("archive_filter") or "").strip():
                params["$filter"] = cfg["archive_filter"].strip()
            paged = True
        else:
            raise SuperOfficeError(f"Unbekannte Datenquelle: {mode}")

        rows: list[dict[str, Any]] = []
        async with httpx.AsyncClient(timeout=TIMEOUT) as client:
            url: str = path
            current_params: dict | None = params
            for _ in range(MAX_PAGES):
                data = await self._get(client, url, current_params)
                page = data.get("value")
                if page is None and isinstance(data, list):
                    page = data
                if page is None:
                    raise SuperOfficeError("Antwort enthält keine 'value'-Liste")
                rows.extend(page)
                if log:
                    r = log(f"SuperOffice: {len(rows)} Datensätze geladen")
                    if r is not None:
                        await r
                if max_rows and len(rows) >= max_rows:
                    return rows[:max_rows]
                next_link = data.get("odata.nextLink") or data.get("@odata.nextLink")
                if next_link and page:
                    url, current_params = urljoin(self.api_base or "", next_link), None
                elif paged and len(page) >= page_size:
                    params["$skip"] += page_size
                    url, current_params = path, params
                else:
                    break
            else:
                raise SuperOfficeError("Zu viele Seiten – Abbruch")
        return rows


def new_state() -> str:
    return secrets.token_urlsafe(24)
