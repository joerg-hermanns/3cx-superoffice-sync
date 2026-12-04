"""Abgleich der Kontakte mit einem Kontaktordner einer (Shared-)Mailbox in Exchange Online (Microsoft Graph).

Anmeldung als Anwendung (Client Credentials) mit der Anwendungsberechtigung Contacts.ReadWrite.
Jeder von dieser App angelegte Kontakt trägt zwei erweiterte MAPI-Eigenschaften:
  * SuperOfficeKey  – Schlüssel des Datensatzes (Zuordnung ohne lokale Tabelle, übersteht ein gelöschtes data/)
  * SuperOfficeHash – Prüfsumme der übertragenen Felder (nur geänderte Kontakte werden geschrieben)
Kontakte ohne diese Eigenschaft (z. B. von Hand angelegte) werden nie verändert oder gelöscht.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
from typing import Any

import httpx

from .i18n import t

GRAPH = "https://graph.microsoft.com/v1.0"
LOGIN = "https://login.microsoftonline.com"
TIMEOUT = httpx.Timeout(60.0, connect=10.0)
CONCURRENCY = 4  # Exchange erlaubt 4 gleichzeitige Anfragen je Mailbox und App
MAX_RETRIES = 6
PAGE = 1000

# Namensraum der eigenen erweiterten Eigenschaften (fest, darf sich nie ändern)
_NS = "{6f3c2a51-7d4e-4b8a-9c1e-35b0ff1ce001}"
PROP_KEY = f"String {_NS} Name SuperOfficeKey"
PROP_HASH = f"String {_NS} Name SuperOfficeHash"
# Telefonfelder ohne eigene Graph-Eigenschaft -> MAPI-Eigenschaften
PROP_FAX = "String 0x3A24"     # PidTagBusinessFaxNumber
PROP_OTHER = "String 0x3A1F"   # PidTagOtherTelephoneNumber
PROP_PAGER = "String 0x3A21"   # PidTagPagerTelephoneNumber

_GUID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_MAILBOX = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# Feldzuordnung 3CX-Feld -> Exchange-Kontakt (für die Anzeige in der Oberfläche)
FIELD_MAP = [
    ("FirstName", "First name (givenName)"),
    ("LastName", "Last name (surname)"),
    ("CompanyName", "Company (companyName)"),
    ("Title", "Job title (jobTitle)"),
    ("Department", "Department (department)"),
    ("Email", "Email (emailAddresses)"),
    ("Business", "Business phone (businessPhones 1)"),
    ("Business2", "Business phone 2 (businessPhones 2)"),
    ("Mobile2", "Mobile phone (mobilePhone)"),
    ("Home", "Home phone (homePhones 1)"),
    ("Home2", "Home phone 2 (homePhones 2)"),
    ("BusinessFax", "Business fax"),
    ("Other", "Other phone"),
    ("Pager", "Pager"),
    ("BusinessStreet", "Business street (businessAddress.street)"),
    ("BusinessStreet2", "Business street, line 2 (businessAddress.street, new line)"),
    ("BusinessPostalCode", "Business postal code (businessAddress.postalCode)"),
    ("BusinessCity", "Business city (businessAddress.city)"),
    ("BusinessState", "Business state (businessAddress.state)"),
    ("BusinessCountry", "Business country (businessAddress.countryOrRegion)"),
]


class ExchangeError(Exception):
    pass


def validate(cfg: dict[str, Any]) -> list[str]:
    """Fehlermeldungen für die Einstellungen (leer = in Ordnung)."""
    errors = []
    if not cfg.get("enabled"):
        return errors
    if not _GUID.match(cfg.get("tenant_id", "")):
        errors.append(t("Exchange: directory (tenant) ID is missing or not a GUID"))
    if not _GUID.match(cfg.get("client_id", "")):
        errors.append(t("Exchange: application (client) ID is missing or not a GUID"))
    if not _MAILBOX.match(cfg.get("mailbox", "")):
        errors.append(t("Exchange: shared mailbox address is missing or invalid"))
    if not cfg.get("use_default_folder"):
        if not (cfg.get("folder") or "").strip():
            errors.append(t("Exchange: contacts folder name is missing (or choose “Use default contacts folder”)"))
        elif len(cfg["folder"]) > 200:
            errors.append(t("Exchange: folder name too long"))
    return errors


def to_graph(data: dict[str, str]) -> dict[str, Any]:
    """3CX-Kontaktfelder -> Graph-Kontakt (ohne die eigenen Zuordnungs-Eigenschaften).
    Leere Felder werden ausdrücklich geleert, damit entfernte Werte auch in Exchange verschwinden."""
    g = lambda k: (data.get(k) or "").strip()  # noqa: E731
    first, last, company = g("FirstName"), g("LastName"), g("CompanyName")
    display = " ".join(x for x in (first, last) if x) or company
    email = g("Email")
    return {
        "givenName": first or None,
        "surname": last or None,
        "displayName": display,
        "fileAs": ", ".join(x for x in (last, first) if x) or company,
        "companyName": company or None,
        "jobTitle": g("Title") or None,
        "department": g("Department") or None,
        "emailAddresses": [{"address": email, "name": display or email}] if email else [],
        "businessPhones": [x for x in (g("Business"), g("Business2")) if x],
        "homePhones": [x for x in (g("Home"), g("Home2")) if x],
        "mobilePhone": g("Mobile2") or None,
        "businessAddress": {
            "street": "\n".join(x for x in (g("BusinessStreet"), g("BusinessStreet2")) if x),
            "postalCode": g("BusinessPostalCode"), "city": g("BusinessCity"),
            "state": g("BusinessState"), "countryOrRegion": g("BusinessCountry"),
        },
        "singleValueExtendedProperties": [
            {"id": PROP_FAX, "value": g("BusinessFax")},
            {"id": PROP_OTHER, "value": g("Other")},
            {"id": PROP_PAGER, "value": g("Pager")},
        ],
    }


def graph_hash(body: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:32]


def with_marker(body: dict[str, Any], key: str, h: str) -> dict[str, Any]:
    out = dict(body)
    out["singleValueExtendedProperties"] = list(body["singleValueExtendedProperties"]) + [
        {"id": PROP_KEY, "value": key}, {"id": PROP_HASH, "value": h}]
    return out


def _prop(item: dict[str, Any], prop_id: str) -> str:
    for p in item.get("singleValueExtendedProperties") or []:
        # Graph liefert die ID teils mit anderer Groß-/Kleinschreibung zurück
        if str(p.get("id", "")).lower() == prop_id.lower():
            return str(p.get("value") or "")
    return ""


class ExchangeClient:
    def __init__(self, cfg: dict[str, Any]):
        errors = validate({**cfg, "enabled": True})
        if not cfg.get("client_secret"):
            errors.append(t("Exchange: client secret is missing"))
        if errors:
            raise ExchangeError(" · ".join(errors))
        self.cfg = cfg
        self.mailbox = cfg["mailbox"].strip()
        # Standard-Kontaktordner: Graph-Pfad /users/{mailbox}/contacts adressiert ihn unabhängig von seinem
        # (sprachabhängigen) Namen – „Kontakte“, „Contacts“, „Contactpersonen“ … – daher kein Namensvergleich
        self.use_default = bool(cfg.get("use_default_folder"))
        self.folder_name = "" if self.use_default else (cfg.get("folder") or "").strip()
        self._token = ""
        self._expires = 0.0
        self._token_lock = asyncio.Lock()
        self._sem = asyncio.Semaphore(CONCURRENCY)
        self.client = httpx.AsyncClient(timeout=TIMEOUT)
        self.folder_id = ""

    async def __aenter__(self) -> "ExchangeClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.client.aclose()

    # --- Grundlagen -------------------------------------------------------------------------

    async def _auth(self) -> None:
        async with self._token_lock:
            if self._token and time.time() < self._expires:
                return
            resp = await self.client.post(
                f"{LOGIN}/{self.cfg['tenant_id']}/oauth2/v2.0/token",
                data={"grant_type": "client_credentials", "client_id": self.cfg["client_id"],
                      "client_secret": self.cfg["client_secret"],
                      "scope": "https://graph.microsoft.com/.default"})
            if resp.status_code != 200:
                try:
                    detail = resp.json().get("error_description", "").split("\r\n")[0]
                except ValueError:
                    detail = resp.text[:300]
                raise ExchangeError(t("Microsoft login failed ({status}): {detail}",
                                      status=resp.status_code, detail=detail))
            data = resp.json()
            self._token = data.get("access_token", "")
            self._expires = time.time() + max(60, int(data.get("expires_in", 3600)) - 120)

    async def _request(self, method: str, url: str, **kwargs) -> httpx.Response:
        if not url.startswith("https://"):
            url = f"{GRAPH}/users/{self.mailbox}/{url}"
        async with self._sem:
            for attempt in range(MAX_RETRIES):
                if not self._token or time.time() >= self._expires:
                    await self._auth()
                try:
                    resp = await self.client.request(
                        method, url, headers={"Authorization": f"Bearer {self._token}"}, **kwargs)
                except httpx.TransportError as exc:
                    if attempt == MAX_RETRIES - 1:
                        raise ExchangeError(t("Connection to Microsoft Graph failed: {exc}", exc=exc)) from exc
                    await asyncio.sleep(2 ** attempt)
                    continue
                if resp.status_code == 401 and attempt == 0:
                    self._token = ""
                    continue
                if resp.status_code in (429, 503, 504) and attempt < MAX_RETRIES - 1:
                    # Drosselung: Wartezeit aus Retry-After, sonst exponentiell
                    try:
                        wait = float(resp.headers.get("Retry-After", ""))
                    except ValueError:
                        wait = 2 ** attempt
                    await asyncio.sleep(min(max(wait, 1), 120))
                    continue
                return resp
        raise ExchangeError(t("Microsoft Graph: no response after several attempts"))

    @staticmethod
    def _fail(resp: httpx.Response, what: str) -> None:
        try:
            err = resp.json().get("error", {})
            detail = f"{err.get('code', '')}: {err.get('message', '')}".strip(": ")
        except ValueError:
            detail = resp.text[:300]
        hint = ""
        if resp.status_code == 403 or "AccessDenied" in detail:
            hint = t(" – the app has no access to this mailbox: check the role assignment “Application Contacts.ReadWrite” (RBAC for applications) or the application permission Contacts.ReadWrite with admin consent; changes may take up to an hour to take effect")
        elif "MailboxNotEnabled" in detail or (resp.status_code == 404 and "ResourceNotFound" in detail):
            hint = t(" – mailbox not found: check the address")
        raise ExchangeError(t("{what} failed ({status}): {detail}",
                              what=what, status=resp.status_code, detail=detail) + hint)

    # --- Ordner --------------------------------------------------------------------------

    def _contacts_path(self) -> str:
        return "contacts" if self.use_default else f"contactFolders/{self.folder_id}/contacts"

    @property
    def where(self) -> str:
        return t("default contacts folder") if self.use_default else t("folder “{name}”", name=self.folder_name)

    async def find_folder(self) -> str | None:
        """ID des konfigurierten Kontaktordners (oberste Ebene); None = existiert nicht. "" = Standardordner."""
        if self.use_default:
            # existiert immer; Abruf prüft nur Zugriff und Mailbox
            resp = await self._request("GET", "contacts", params={"$top": 1, "$select": "id"})
            if resp.status_code != 200:
                self._fail(resp, t("Reading default contacts folder"))
            return ""
        name = self.folder_name.replace("'", "''")
        resp = await self._request("GET", "contactFolders",
                                   params={"$filter": f"displayName eq '{name}'", "$select": "id,displayName"})
        if resp.status_code != 200:
            self._fail(resp, t("Reading contacts folder"))
        items = resp.json().get("value", [])
        return items[0]["id"] if items else None

    async def ensure_folder(self, create: bool = True) -> bool:
        """Setzt folder_id; legt den Ordner bei Bedarf an. False = Ordner fehlt (und create=False)."""
        found = await self.find_folder()
        if found is not None:
            self.folder_id = found
            return True
        if not create:
            return False
        resp = await self._request("POST", "contactFolders", json={"displayName": self.folder_name})
        if resp.status_code not in (200, 201):
            self._fail(resp, t("Creating contacts folder “{name}”", name=self.folder_name))
        self.folder_id = resp.json()["id"]
        return True

    # --- Kontakte ------------------------------------------------------------------------

    async def list_contacts(self) -> list[dict[str, Any]]:
        """Alle Kontakte des Ordners: id, displayName, key, hash (key leer = nicht von dieser App)."""
        out: list[dict[str, Any]] = []
        url: str | None = self._contacts_path()
        params: dict[str, Any] | None = {
            "$select": "id,displayName", "$top": PAGE,
            "$expand": f"singleValueExtendedProperties($filter=id eq '{PROP_KEY}' or id eq '{PROP_HASH}')",
        }
        while url:
            resp = await self._request("GET", url, params=params)
            if resp.status_code != 200:
                self._fail(resp, t("Reading contacts"))
            body = resp.json()
            for item in body.get("value", []):
                out.append({"id": item["id"], "displayName": item.get("displayName", ""),
                            "key": _prop(item, PROP_KEY), "hash": _prop(item, PROP_HASH)})
            url, params = body.get("@odata.nextLink"), None
        return out

    async def create_contact(self, body: dict[str, Any]) -> str:
        body = {k: v for k, v in body.items() if v is not None}
        resp = await self._request("POST", self._contacts_path(), json=body)
        if resp.status_code not in (200, 201):
            self._fail(resp, t("Creating contact"))
        return resp.json()["id"]

    async def update_contact(self, contact_id: str, body: dict[str, Any]) -> bool:
        """False, wenn der Kontakt nicht mehr existiert."""
        resp = await self._request("PATCH", f"contacts/{contact_id}", json=body)
        if resp.status_code == 404:
            return False
        if resp.status_code != 200:
            self._fail(resp, t("Updating contact"))
        return True

    async def delete_contact(self, contact_id: str) -> None:
        resp = await self._request("DELETE", f"contacts/{contact_id}")
        if resp.status_code not in (204, 404):
            self._fail(resp, t("Deleting contact"))

