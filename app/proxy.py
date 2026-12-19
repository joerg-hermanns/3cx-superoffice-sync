"""Client-Adresse hinter einem Reverse Proxy (ASGI-Variante des Moduls aus mailrouter-office365).

Nur Anfragen, die *von* einem vertrauenswürdigen Proxy kommen, dürfen die Client-Adresse per X-Forwarded-For
(oder X-Real-IP) und Schema/Host per X-Forwarded-Proto / X-Forwarded-Host setzen. Bei allen anderen werden diese
Header entfernt – sonst könnte jeder Client seine IP fälschen und die Zugriffsliste bzw. die Login-Sperre umgehen.

TRUSTED_PROXIES: kommagetrennte IPs, Netze oder Hostnamen (z. B. der Containername des Proxys – wird über Dockers
internes DNS aufgelöst und regelmäßig aktualisiert, übersteht also wechselnde Container-IPs),
"*" = jeder, "none" = kein Proxy.
Standard: Loopback + Docker-Netze (172.16.0.0/12), also ein Proxy auf dem Docker-Host oder in einem anderen Container.
PROXY_HOPS: Anzahl hintereinander geschalteter Proxys, die an X-Forwarded-For anhängen (Standard 1).
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import socket
import time

log = logging.getLogger(__name__)

DEFAULT_TRUSTED = "127.0.0.1/8, ::1, 172.16.0.0/12"
_PROXY_HEADERS = {b"x-forwarded-for", b"x-forwarded-proto", b"x-forwarded-host", b"x-forwarded-port",
                  b"x-forwarded-prefix", b"x-real-ip", b"forwarded"}


DNS_TTL = 60          # Hostnamen spätestens nach so vielen Sekunden neu auflösen
DNS_MISS_RETRY = 10   # bei unbekanntem Absender frühestens nach so vielen Sekunden erneut auflösen (Proxy-Neustart)
_NAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,251}[A-Za-z0-9])?$")


def _ip(value: str | None):
    try:
        ip = ipaddress.ip_address((value or "").split("%")[0])
    except ValueError:
        return None
    return ip.ipv4_mapped if ip.version == 6 and ip.ipv4_mapped else ip


def _resolve(name: str) -> set:
    infos = socket.getaddrinfo(name, None, proto=socket.IPPROTO_TCP)
    return {ip for ip in (_ip(i[4][0]) for i in infos) if ip}


def _reverse(ip: str) -> str | None:
    """Containername zu einer IP (Dockers DNS liefert „name.netz“) – nur wenn er wieder auf die IP zeigt."""
    try:
        name = socket.gethostbyaddr(ip)[0].rstrip(".")
    except (OSError, UnicodeError):
        return None
    target = _ip(ip)
    for candidate in dict.fromkeys((name.split(".")[0], name)):
        if _NAME_RE.match(candidate) and not _ip(candidate):
            try:
                if target in _resolve(candidate):
                    return candidate
            except (OSError, UnicodeError):
                pass
    return None


def parse_entries(value: str) -> tuple[list | None, list[str]]:
    """(Netze, Hostnamen). Netze None = jedem Peer vertrauen; [] = keinem."""
    value = (value or "").strip()
    if value == "*":
        return None, []
    if value.lower() in ("", "none", "off"):
        return [], []
    nets, names = [], []
    for part in value.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            if _NAME_RE.match(part) and not part.replace(".", "").isdigit():
                names.append(part.lower())
            else:
                from .i18n import t
                log.error(t("TRUSTED_PROXIES: “%s” is neither an IP address, a network nor a host name – ignored"),
                          part)
    return nets, names


def parse_networks(value: str) -> list | None:
    """Nur die Netze (ohne Hostnamen). None = jedem Peer vertrauen; [] = keinem."""
    return parse_entries(value)[0]


class TrustedProxyMiddleware:
    def __init__(self, app, trusted: str | None = None, hops: int | None = None, resolve=None, reverse=None,
                 clock=time.monotonic):
        self.app = app
        self.resolve_fn, self.reverse_fn, self.clock = resolve or _resolve, reverse or _reverse, clock
        if trusted is None and not os.environ.get("TRUSTED_PROXIES", "").strip():
            from .i18n import t
            log.warning(t("TRUSTED_PROXIES is not set – loopback and all Docker networks (%s) are trusted as proxies. If the port "
                          "is published directly, a client may be able to fake its address. Please enter the "
                          "address or container name of your reverse proxy, or “none” if there is none. The address of the proxy is "
                          "logged with the first request that comes through it."), DEFAULT_TRUSTED)
        self.explicit = trusted is not None or bool(os.environ.get("TRUSTED_PROXIES", "").strip())
        trusted = os.environ.get("TRUSTED_PROXIES", DEFAULT_TRUSTED) if trusted is None else trusted
        self.networks, self.names = parse_entries(trusted)
        self.resolved: dict[str, set] = {}     # Hostname → zuletzt aufgelöste Adressen
        self._errors: set[str] = set()         # Hostnamen, deren Auflösungsfehler schon gemeldet wurde
        self._resolved_at = -1e9
        self._seen: set[tuple[str, bool]] = set()  # schon gemeldete Proxys (Adresse, vertraut) – je einmal ins Log
        try:
            env_hops = int(os.environ.get("PROXY_HOPS", "1"))
        except ValueError:
            env_hops = 1
        self.hops = max(1, env_hops if hops is None else hops)

    def trusted(self, peer: str | None) -> bool:
        if self.networks is None:
            return True
        ip = _ip(peer)
        if ip is None:
            return False
        return any(ip in n for n in self.networks) or any(ip in ips for ips in self.resolved.values())

    def _refresh_names(self) -> None:
        """Hostnamen auflösen (blockierend – läuft in einem Thread). Bei Fehlern bleiben die letzten Adressen gültig."""
        from .i18n import t
        for name in self.names:
            try:
                ips = self.resolve_fn(name)
                if not ips:
                    raise OSError(t("no addresses"))
            except (OSError, UnicodeError) as exc:
                if name not in self._errors:
                    self._errors.add(name)
                    log.warning(t("TRUSTED_PROXIES: %s cannot be resolved (%s)"), name, exc)
                continue
            self._errors.discard(name)
            old = self.resolved.get(name)
            if old != ips:
                shown = ", ".join(sorted(map(str, ips)))
                if old:
                    log.info(t("TRUSTED_PROXIES: %s now resolves to %s (previously %s)"), name, shown,
                             ", ".join(sorted(map(str, old))))
                else:
                    log.info(t("TRUSTED_PROXIES: %s resolves to %s"), name, shown)
            self.resolved[name] = ips

    async def _ensure_resolved(self, peer: str | None) -> None:
        """Hostnamen nach Ablauf der TTL neu auflösen – und vorzeitig, wenn ein unbekannter Absender kommt
        (der Proxy-Container könnte nach einem Neustart eine neue IP haben)."""
        if not self.names:
            return
        age = self.clock() - self._resolved_at
        if age < DNS_TTL and (age < DNS_MISS_RETRY or self.trusted(peer)):
            return
        self._resolved_at = self.clock()   # vor dem await: parallele Anfragen lösen nicht noch einmal auf
        await asyncio.get_running_loop().run_in_executor(None, self._refresh_names)

    async def _report(self, peer: str, trusted: bool, client: str) -> None:
        """Einmal je Proxy-Adresse ins Log schreiben, über welchen Proxy Anfragen kommen –
        damit sich TRUSTED_PROXIES leicht ausfüllen lässt."""
        if (peer, trusted) in self._seen or len(self._seen) > 1000:
            return
        self._seen.add((peer, trusted))
        from .i18n import t
        name = None
        if (not trusted or not self.explicit) and (_ip(peer) and _ip(peer).is_private):
            # Containername des Proxys ermitteln – der bleibt gültig, auch wenn sich die IP ändert
            # (nur bei privaten Adressen: Container-Namen gibt es nur dort, und fremde Rückwärtsauflösungen sparen wir uns)
            name = await asyncio.get_running_loop().run_in_executor(None, self.reverse_fn, peer)
        entry = name or peer
        if trusted:
            log.info(t("Requests arrive via the proxy %s (client address from its X-Forwarded-For header: %s)."),
                     peer, client)
            if not self.explicit:
                log.warning(t("TRUSTED_PROXIES is not set – recommended entry in .env: TRUSTED_PROXIES=%s"), entry)
        else:
            log.warning(t("Proxy header (X-Forwarded-For) from %s ignored – this address is not in TRUSTED_PROXIES, "
                          "so the access list sees %s instead of the real client. If this is your reverse proxy, "
                          "enter it in .env: TRUSTED_PROXIES=%s"), peer, peer, entry)

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        client = scope.get("client")
        peer = client[0] if client else None
        headers = scope.get("headers", [])
        scope = dict(scope)
        await self._ensure_resolved(peer)
        if not self.trusted(peer):
            if peer and any(k.lower() in (b"x-forwarded-for", b"x-real-ip") for k, _ in headers):
                await self._report(peer, False, "")
            scope["headers"] = [(k, v) for k, v in headers if k.lower() not in _PROXY_HEADERS]
            return await self.app(scope, receive, send)

        h = {k.lower(): v.decode("latin-1") for k, v in headers}
        xff = h.get(b"x-forwarded-for") or h.get(b"x-real-ip")  # nginx sendet oft nur X-Real-IP
        if xff:
            parts = [p.strip() for p in xff.split(",") if p.strip()]
            if len(parts) >= self.hops:
                scope["client"] = (parts[-self.hops], 0)
                if peer:
                    await self._report(peer, True, parts[-self.hops])
        proto = h.get(b"x-forwarded-proto")
        if proto:
            scope["scheme"] = proto.split(",")[0].strip().lower()
        host = h.get(b"x-forwarded-host")
        if host:
            host = host.split(",")[0].strip()
            scope["headers"] = [(k, v) for k, v in headers if k.lower() != b"host"] + [(b"host", host.encode())]
        return await self.app(scope, receive, send)
