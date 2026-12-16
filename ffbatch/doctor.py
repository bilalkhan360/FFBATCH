"""Self-check for the network path to fuckingfast.co.

The host is fronted by Cloudflare and is SNI-filtered on some ISPs. When the
TCP connection opens but the TLS handshake is reset, every request fails with
an opaque error and no amount of retrying helps. This module turns that into a
plain diagnosis plus the concrete thing to do about it.
"""

from __future__ import annotations

import socket
import ssl
from dataclasses import dataclass
from typing import Callable

PROBE_HOST = "fuckingfast.co"
PROBE_PATH = "/"
TIMEOUT = 8.0


@dataclass
class Step:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class Report:
    steps: list[Step]

    @property
    def ok(self) -> bool:
        return all(s.ok for s in self.steps)

    @property
    def verdict(self) -> str:
        failed = [s for s in self.steps if not s.ok]
        if not failed:
            return "All good - fuckingfast.co is reachable from this machine."
        if any(s.name == "DNS" for s in failed):
            return "DNS is failing. Check the connection or set a different DNS server."
        if any(s.name == "TLS handshake" for s in failed):
            return (
                "TCP opens but the TLS handshake gets reset: your network is "
                "filtering this hostname (SNI filter). It is not the app. "
                "Fix: turn on a VPN or set a system proxy, then run Check again."
            )
        if any(s.name == "HTTP" for s in failed):
            return "TLS works but HTTPS returns an error - try again shortly."
        return "Something else is off; see the details above."


def _dns() -> Step:
    try:
        infos = socket.getaddrinfo(PROBE_HOST, 443, socket.AF_INET)
        ips = sorted({i[4][0] for i in infos})
        return Step("DNS", True, ", ".join(ips[:3]) or "no A record")
    except socket.gaierror as exc:
        return Step("DNS", False, str(exc))


def _tcp() -> Step:
    try:
        with socket.create_connection((PROBE_HOST, 443), TIMEOUT):
            return Step("TCP 443", True, "port open")
    except OSError as exc:
        return Step("TCP 443", False, str(exc))


def _tls() -> Step:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    try:
        raw = socket.create_connection((PROBE_HOST, 443), TIMEOUT)
    except OSError as exc:
        return Step("TLS handshake", False, f"connect failed: {exc}")
    try:
        with ctx.wrap_socket(raw, server_hostname=PROBE_HOST) as tls:
            return Step("TLS handshake", True, tls.version() or "ok")
    except ssl.SSLError as exc:
        return Step("TLS handshake", False, f"reset during handshake: {exc.reason or exc}")
    except OSError as exc:
        return Step("TLS handshake", False, f"connection reset: {exc}")
    finally:
        try:
            raw.close()
        except OSError:
            pass


def _http() -> Step:
    try:
        from curl_cffi import requests as cr

        resp = cr.get(f"https://{PROBE_HOST}{PROBE_PATH}", impersonate="chrome", timeout=TIMEOUT)
        challenge = "Just a moment" in resp.text
        return Step(
            "HTTP",
            resp.status_code < 400,
            f"status {resp.status_code}" + (" (Cloudflare check)" if challenge else ""),
        )
    except ImportError:
        pass
    except Exception as exc:  # noqa: BLE001
        return Step("HTTP", False, str(exc)[:120])

    import urllib.error
    import urllib.request

    try:
        with urllib.request.urlopen(f"https://{PROBE_HOST}{PROBE_PATH}", timeout=TIMEOUT) as r:
            return Step("HTTP", True, f"status {r.status}")
    except urllib.error.HTTPError as exc:
        return Step("HTTP", exc.code < 400, f"status {exc.code}")
    except Exception as exc:  # noqa: BLE001
        return Step("HTTP", False, str(exc)[:120])


def check(on_step: Callable[[Step], None] | None = None) -> Report:
    steps: list[Step] = []
    for fn in (_dns, _tcp, _tls, _http):
        step = fn()
        steps.append(step)
        if on_step:
            on_step(step)
        if not step.ok:
            break
    return Report(steps)
