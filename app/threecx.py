"""3CX V20 Configuration API (XAPI) – Firmen-Telefonbuch (Contacts)."""
from __future__ import annotations

import time
from typing import Any

import httpx

TIMEOUT = httpx.Timeout(30.0, connect=10.0)
PAGE = 500


class ThreeCXError(Exception):
    pass


class ThreeCXClient:
    def __init__(self, cfg: dict[str, Any]):
        base = (cfg.get("base_url") or "").strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise ThreeCXError("3CX-URL fehlt oder ist ungültig (z.B. https://pbx.firma.de:5001)")
        if not cfg.get("client_id") or not cfg.get("client_secret"):
            raise ThreeCXError("3CX Client-ID bzw. API-Key fehlt")
        self.base = base
        self.cfg = cfg
        self._token: str | None = None
        self._expires = 0.0
        self.client = httpx.AsyncClient(timeout=TIMEOUT, verify=bool(cfg.get("verify_tls", True)))

    async def __aenter__(self) -> "ThreeCXClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.client.aclose()

    async def _auth(self) -> None:
        resp = await self.client.post(
            f"{self.base}/connect/token",
            data={
                "grant_type": "client_credentials",
                "client_id": self.cfg["client_id"],
                "client_secret": self.cfg["client_secret"],
            },
        )
        if resp.status_code != 200:
            raise ThreeCXError(f"3CX-Anmeldung fehlgeschlagen ({resp.status_code}): {resp.text[:300]}")
        data = resp.json()
        self._token = data.get("access_token")
        if not self._token:
            raise ThreeCXError("3CX-Anmeldung: kein access_token erhalten")
        self._expires = time.time() + max(60, int(data.get("expires_in", 3600)) - 60)

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        for attempt in range(2):
            if not self._token or time.time() >= self._expires:
                await self._auth()
            resp = await self.client.request(
                method,
                f"{self.base}/xapi/v1/{path}",
                headers={"Authorization": f"Bearer {self._token}", "Accept": "application/json"},
                **kwargs,
            )
            if resp.status_code == 401 and attempt == 0:
                self._token = None
                continue
            return resp
        raise ThreeCXError("3CX: nicht autorisiert (401)")

    @staticmethod
    def _fail(resp: httpx.Response, what: str) -> None:
        raise ThreeCXError(f"{what} fehlgeschlagen ({resp.status_code}): {resp.text[:300]}")

    async def list_contact_ids(self) -> set[str]:
        ids: set[str] = set()
        skip = 0
        while True:
            resp = await self._request(
                "GET", "Contacts", params={"$select": "Id", "$top": PAGE, "$skip": skip}
            )
            if resp.status_code != 200:
                self._fail(resp, "Kontakte lesen")
            page = resp.json().get("value", [])
            ids.update(str(c["Id"]) for c in page if "Id" in c)
            if len(page) < PAGE:
                return ids
            skip += PAGE

    async def create_contact(self, data: dict[str, str]) -> str:
        resp = await self._request("POST", "Contacts", json=data)
        if resp.status_code not in (200, 201):
            self._fail(resp, "Kontakt anlegen")
        body = resp.json()
        if "Id" not in body:
            raise ThreeCXError("Kontakt angelegt, aber keine Id erhalten")
        return str(body["Id"])

    async def update_contact(self, contact_id: str, data: dict[str, str]) -> bool:
        """False, wenn der Kontakt in 3CX nicht (mehr) existiert."""
        resp = await self._request("PATCH", f"Contacts({int(contact_id)})", json=data)
        if resp.status_code == 404:
            return False
        if resp.status_code not in (200, 204):
            self._fail(resp, "Kontakt aktualisieren")
        return True

    async def delete_contact(self, contact_id: str) -> None:
        resp = await self._request("DELETE", f"Contacts({int(contact_id)})")
        if resp.status_code not in (200, 204, 404):
            self._fail(resp, "Kontakt löschen")
