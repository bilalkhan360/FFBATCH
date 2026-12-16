"""Network environment detection.

The host is reachable only through some paths on some networks, so before
downloading we work out how this machine can get out: an explicit setting, an
environment variable, the Windows system proxy, or a proxy client that is
running but not in system-proxy mode.

An empty probe against Cloudflare's front door tells us immediately whether the
hostname is filtered, which is turned into a sentence a human can act on.
"""

from __future__ import annotations

import os
import socket
import ssl
from urllib.parse import urlparse

# ports used by the popular local proxy clients
CANDIDATE_PORTS = (7890, 7897, 7891, 1080, 10808, 10809, 2080, 8889, 8080, 3128)

PROBE_HOST = "fuckingfast.co"
PROBE_IP_FALLBACK = "104.18.2.176"


def _clean(proxy: str) -> str | None:
    proxy = (proxy or "").strip()
    if not proxy:
        return None
    if "://" not in proxy:
        proxy = "http://" + proxy
    parsed = urlparse(proxy)
    if not parsed.hostname or not parsed.port:
        return None
    return f"http://{parsed.hostname}:{parsed.port}"


def from_env() -> str | None:
    for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY"):
        found = _clean(os.getenv(name, ""))
        if found:
            return found
    return None


def from_registry() -> str | None:
    """The Windows per-user proxy setting (WinINET)."""
    try:
        import winreg
    except ImportError:
        return None
    try:
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
        )
    except OSError:
        return None
    try:
        enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
        if not enabled:
            return None
        server, _ = winreg.QueryValueEx(key, "ProxyServer")
    except OSError:
        return None
    finally:
        key.Close()
    # "host:port" or "http=host:port;https=host:port"
    if "=" in server:
        parts = dict(p.split("=", 1) for p in server.split(";") if "=" in p)
        server = parts.get("https") or parts.get("http") or ""
    return _clean(server)


def _port_open(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), 0.4):
            return True
    except OSError:
        return False


def from_local_clients() -> str | None:
    """A proxy client that is running but has system proxy switched off."""
    for port in CANDIDATE_PORTS:
        if _port_open(port):
            return f"http://127.0.0.1:{port}"
    return None


def detect() -> str | None:
    for source in (from_env, from_registry, from_local_clients):
        found = source()
        if found:
            return found
    return None


def _tls(host: str, ip: str | None, proxy: str | None = None, use_sni: bool = True) -> bool:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    raw = None
    wrapped = None
    try:
        if proxy:
            parsed = urlparse(proxy)
            raw = socket.create_connection((parsed.hostname, parsed.port), 6)
            raw.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n\r\n".encode())
            head = b""
            while b"\r\n\r\n" not in head:
                piece = raw.recv(1024)
                if not piece:
                    return False
                head += piece
            if b" 200" not in head.split(b"\r\n")[0]:
                return False
            wrapped = ctx.wrap_socket(raw, server_hostname=host if use_sni else None)
            return True
        raw = socket.create_connection((ip or host, 443), 6)
        wrapped = ctx.wrap_socket(raw, server_hostname=host if use_sni else None)
        return True
    except (OSError, ssl.SSLError, TypeError):
        return False
    finally:
        for sock in (wrapped, raw):
            try:
                if sock is not None:
                    sock.close()
            except OSError:
                pass


def _tcp(host: str, port: int = 443, timeout: float = 6.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout):
            return True
    except OSError:
        return False


def hostname_blocked() -> bool:
    """True when TCP gets through but the handshake for this host is cut.

    That combination is what a name-based filter looks like. If TCP itself
    fails, this is a plain connectivity problem instead and the dialog should
    not claim the host is filtered.
    """
    if _tls(PROBE_HOST, None):
        return False  # handshake fine, nothing to explain
    return _tcp(PROBE_HOST) or _tcp(PROBE_IP_FALLBACK)


def works(proxy: str | None) -> bool:
    if proxy is None:
        return _tls(PROBE_HOST, None)
    return _tls(PROBE_HOST, None, proxy=proxy)


def works_reliably(proxy: str | None, tries: int = 3) -> bool:
    """Fragmented tunnels are probabilistic; one failure proves nothing."""
    return any(works(proxy) for _ in range(tries))


def find_path() -> tuple[str | None, "FragProxy | None", str]:
    """Work out how this machine can reach the host.

    Returns ``(proxy_url, frag_proxy, description)``. ``frag_proxy`` is kept so
    the caller can shut it down; it must stay alive for the whole run.
    """
    from .fragproxy import FragProxy

    env = detect()
    if env and works(env):
        return env, None, f"using proxy {env}"
    if works(None):
        return None, None, "direct connection"

    # The hostname is filtered. Try tunnelling it past the filter.
    frag = FragProxy()
    if works_reliably(frag.url):
        return frag.url, frag, "host is filtered - tunnelling the handshake past it"
    frag.close()

    if env:
        return None, None, f"proxy {env} did not help"
    return None, None, "no route"


def explain(reset: bool) -> str:
    if reset:
        return (
            "fuckingfast.co is filtered on this network, and the handshake "
            "tunnel did not get through either. This filter reads the hostname "
            "out of the encrypted handshake, so it needs a VPN or a proxy that "
            "carries the whole connection. Turn one on and press Start again."
        )
    return (
        "The host could not be reached at all. If you are behind a login page "
        "or a captive portal, sort that out first, then press Start again."
    )
