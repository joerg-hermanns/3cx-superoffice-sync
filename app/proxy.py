"""Client-Adresse hinter einem Reverse Proxy (ASGI-Variante des Moduls aus mailrouter-office365).

Nur Anfragen, die *von* einem vertrauenswürdigen Proxy kommen, dürfen die Client-Adresse per X-Forwarded-For
(oder X-Real-IP) und Schema/Host per X-Forwarded-Proto / X-Forwarded-Host setzen. Bei allen anderen werden diese
Header entfernt – sonst könnte jeder Client seine IP fälschen und die Zugriffsliste bzw. die Login-Sperre umgehen.

TRUSTED_PROXIES: kommagetrennte IPs oder Netze, "*" = jeder, "none" = kein Proxy.
Standard: Loopback + Docker-Netze (172.16.0.0/12), also ein Proxy auf dem Docker-Host oder in einem anderen Container.
PROXY_HOPS: Anzahl hintereinander geschalteter Proxys, die an X-Forwarded-For anhängen (Standard 1).
"""
from __future__ import annotations

import ipaddress
import logging
import os

log = logging.getLogger(__name__)

DEFAULT_TRUSTED = "127.0.0.1/8, ::1, 172.16.0.0/12"
_PROXY_HEADERS = {b"x-forwarded-for", b"x-forwarded-proto", b"x-forwarded-host", b"x-forwarded-port",
                  b"x-forwarded-prefix", b"x-real-ip", b"forwarded"}


def parse_networks(value: str) -> list | None:
    """None = jedem Peer vertrauen; [] = keinem."""
    value = (value or "").strip()
    if value == "*":
        return None
    if value.lower() in ("", "none", "off"):
        return []
    nets = []
    for part in value.replace(";", ",").split(","):
        part = part.strip()
        if part:
            try:
                nets.append(ipaddress.ip_network(part, strict=False))
            except ValueError:
                from .i18n import t
                log.error(t("TRUSTED_PROXIES: “%s” is neither an IP address nor a network – ignored"), part)
    return nets


class TrustedProxyMiddleware:
    def __init__(self, app, trusted: str | None = None, hops: int | None = None):
        self.app = app
        if trusted is None and not os.environ.get("TRUSTED_PROXIES", "").strip():
            from .i18n import t
            log.warning(t("TRUSTED_PROXIES is not set – loopback and all Docker networks (%s) are trusted as proxies. If the port "
                          "is published directly, a client may be able to fake its address. Please enter the "
                          "address of your reverse proxy, or “none” if there is none. The address of the proxy is "
                          "logged with the first request that comes through it."), DEFAULT_TRUSTED)
        self.explicit = trusted is not None or bool(os.environ.get("TRUSTED_PROXIES", "").strip())
        trusted = os.environ.get("TRUSTED_PROXIES", DEFAULT_TRUSTED) if trusted is None else trusted
        self.networks = parse_networks(trusted)
        self._seen: set[tuple[str, bool]] = set()  # schon gemeldete Proxys (Adresse, vertraut) – je einmal ins Log
        try:
            env_hops = int(os.environ.get("PROXY_HOPS", "1"))
        except ValueError:
            env_hops = 1
        self.hops = max(1, env_hops if hops is None else hops)

    def trusted(self, peer: str | None) -> bool:
        if self.networks is None:
            return True
        try:
            ip = ipaddress.ip_address((peer or "").split("%")[0])
        except ValueError:
            return False
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        return any(ip in n for n in self.networks)

    def _report(self, peer: str, trusted: bool, client: str) -> None:
        """Einmal je Proxy-Adresse ins Log schreiben, über welchen Proxy Anfragen kommen –
        damit sich TRUSTED_PROXIES leicht ausfüllen lässt."""
        if (peer, trusted) in self._seen or len(self._seen) > 1000:
            return
        self._seen.add((peer, trusted))
        from .i18n import t
        if trusted:
            log.info(t("Requests arrive via the proxy %s (client address from its X-Forwarded-For header: %s)."),
                     peer, client)
            if not self.explicit:
                log.warning(t("TRUSTED_PROXIES is not set – recommended entry in .env: TRUSTED_PROXIES=%s"), peer)
        else:
            log.warning(t("Proxy header (X-Forwarded-For) from %s ignored – this address is not in TRUSTED_PROXIES, "
                          "so the access list sees %s instead of the real client. If this is your reverse proxy, "
                          "enter it in .env: TRUSTED_PROXIES=%s"), peer, peer, peer)

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        client = scope.get("client")
        peer = client[0] if client else None
        headers = scope.get("headers", [])
        scope = dict(scope)
        if not self.trusted(peer):
            if peer and any(k.lower() in (b"x-forwarded-for", b"x-real-ip") for k, _ in headers):
                self._report(peer, False, "")
            scope["headers"] = [(k, v) for k, v in headers if k.lower() not in _PROXY_HEADERS]
            return await self.app(scope, receive, send)

        h = {k.lower(): v.decode("latin-1") for k, v in headers}
        xff = h.get(b"x-forwarded-for") or h.get(b"x-real-ip")  # nginx sendet oft nur X-Real-IP
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if len(parts) >= self.hops:
                scope["client"] = (parts[-self.hops], 0)
                if peer:
                    self._report(peer, True, parts[-self.hops])
        proto = h.get(b"x-forwarded-proto")
        if proto:
            scope["scheme"] = proto.split(",")[0].strip().lower()
        host = h.get(b"x-forwarded-host")
        if host:
            host = host.split(",")[0].strip()
            scope["headers"] = [(k, v) for k, v in headers if k.lower() != b"host"] + [(b"host", host.encode())]
        return await self.app(scope, receive, send)
