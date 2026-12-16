"""fuckingfast.co resolver.

The host serves a landing page with a single HTMX button:

    <a hx-post="/f/{id}/go" hx-swap="none">DOWNLOAD</a>

POSTing to that endpoint with an empty body returns a bare 200 whose
``HX-Redirect`` header holds the real ``dl.fuckingfast.co/dl/...`` URL.
Direct URLs are short lived, so they are minted lazily, one per worker
slot, right before the transfer starts.

Two transport paths are supported:

* ``impersonate`` - curl_cffi with a real Chrome TLS fingerprint. This is
  the normal path and also clears most Cloudflare interstitial pages.
* ``urllib`` - plain standard library. Used as a fallback and as the only
  path when curl_cffi is unavailable.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass, field
from typing import Iterable
from urllib.parse import urljoin, urlparse

SHARE_RE = re.compile(
    r"https?://(?:www\.)?fuckingfast\.(?:co|net)/(?:f/)?([A-Za-z0-9]+)",
    re.IGNORECASE,
)
DIRECT_RE = re.compile(r"https?://dl\.fuckingfast\.co/dl/[^\s\"'<>]+", re.IGNORECASE)
# filename rides along in the URL fragment: .../pz8s3hqei9jc#Some_File.part01.rar
LABEL_RE = re.compile(r"#([^\s]+)$")
SIZE_RE = re.compile(r"Size:\s*([\d.]+)\s*(KB|MB|GB)", re.IGNORECASE)

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

HX_HEADERS = {
    "HX-Request": "true",
    "HX-Current-URL": "",
    "Referer": "",
    "Accept": "*/*",
}

_UNIT = {"KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3}


class ResolveError(RuntimeError):
    """Raised when a share link cannot be turned into a direct URL."""


class ChallengeError(ResolveError):
    """Cloudflare interstitial - a real browser session is required."""


@dataclass
class Link:
    """One download candidate parsed out of a paste or pasted text."""

    url: str
    file_id: str = ""
    label: str = ""
    group: str = "download"
    size_hint: int = 0
    order: int = 0
    direct: str = ""
    error: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def display(self) -> str:
        return self.label or self.file_id or self.url

    @property
    def is_direct(self) -> bool:
        return bool(DIRECT_RE.match(self.url))


def file_id_from(url: str) -> str:
    m = SHARE_RE.search(url)
    if m:
        return m.group(1)
    if urlparse(url).path:
        tail = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
        if tail and tail != "f":
            return tail
    return ""


def guess_group(label: str, url: str) -> str:
    """Best-effort game name so links from one repack land in one folder."""
    name = label
    if not name:
        m = LABEL_RE.search(url)
        name = m.group(1) if m else ""
    if not name:
        return "download"
    # 1. drop the volume/archive suffix first so the dot survives for later steps
    for pattern in (
        r"\.part\d+\.(?:rar|zip|7z)$",
        r"\.(?:rar|zip|7z|r\d{2,3}|\d{3})$",
    ):
        name = re.sub(pattern, "", name, flags=re.I)
    # 2. drop FitGirl site noise
    name = re.sub(
        r"[-_. ]*fitgirl[-_. ]*repacks?(?:[-_. ]*site)?[-_. ]*", "", name, flags=re.I
    )
    # 3. drop optional-content markers
    name = re.sub(r"[-_. ]*(?:setup|bonus|optional)(?:[-_. ]*\d+)?$", "", name, flags=re.I)
    name = name.strip(" ._-")
    return name or "download"


def natural_key(text: str):
    return [int(p) if p.isdigit() else p.lower() for p in re.split(r"(\d+)", text)]


def parse_links(text: str) -> list[Link]:
    """Pull every fuckingfast share/direct URL out of arbitrary text."""
    links: list[Link] = []
    seen: set[str] = set()
    for line in text.splitlines():
        raw = line.strip().strip("<>()[]*-•·|\"'` \t")
        if not raw:
            continue
        for token in re.findall(r"https?://[^\s\"'<>]+", raw) or ([raw] if "fuckingfast" in raw else []):
            token = token.rstrip(").,;:")
            if "fuckingfast" not in token:
                continue
            if token in seen:
                continue
            seen.add(token)
            label = ""
            m = LABEL_RE.search(token)
            if m:
                label = m.group(1)
            lid = file_id_from(token)
            if token.startswith(("http://fuckingfast", "https://fuckingfast")) and not lid:
                continue
            links.append(
                Link(
                    url=token,
                    file_id=lid,
                    label=label,
                    group=guess_group(label, token),
                )
            )
    links.sort(key=lambda l: natural_key(l.label or l.url))
    for i, link in enumerate(links):
        link.order = i
    return links


class _Transport:
    """Wraps curl_cffi when present, else falls back to urllib."""

    def __init__(self, proxy: str | None = None) -> None:
        self.proxy = proxy
        self._session = None
        self.mode = "urllib"
        try:
            from curl_cffi import requests as cffi_requests

            self._session = cffi_requests.Session(impersonate="chrome")
            if proxy:
                self._session.proxies = {"http": proxy, "https": proxy}
            self.mode = "impersonate"
        except Exception:
            self._session = None

    # -- primitives -------------------------------------------------
    def _cffi(self, method: str, url: str, headers: dict, timeout: float):
        kwargs = {"headers": headers, "timeout": timeout, "allow_redirects": False}
        if method == "POST":
            kwargs["data"] = b""
        return self._session.request(method, url, **kwargs)

    def _urllib(self, method: str, url: str, headers: dict, timeout: float):
        import urllib.request

        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None

        handlers = [NoRedirect()]
        if self.proxy:
            handlers.append(urllib.request.ProxyHandler({"http": self.proxy, "https": self.proxy}))
        opener = urllib.request.build_opener(*handlers)
        req = urllib.request.Request(url, headers=headers, method=method)
        if method == "POST":
            req.data = b""
        try:
            return opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            return exc

    def request(self, method: str, url: str, headers: dict, timeout: float = 30.0):
        if self._session is not None:
            try:
                return self._cffi(method, url, headers, timeout)
            except Exception:
                if self.mode == "impersonate":
                    raise
        return self._urllib(method, url, headers, timeout)

    # -- high level -------------------------------------------------
    def get_page(self, url: str) -> tuple[str, str]:
        headers = dict(BROWSER_HEADERS)
        resp = self.request("GET", url, headers)
        status = getattr(resp, "status_code", None) or getattr(resp, "status", 0)
        body = self._text(resp)
        if status in (403, 503) or "Just a moment" in body or "Enable JavaScript" in body:
            raise ChallengeError(
                "Cloudflare is asking for a browser check. Retry, or use "
                "Tools > Paste direct links."
            )
        if status >= 400:
            raise ResolveError(f"HTTP {status} from {url}")
        return body, getattr(resp, "headers", {}).get("Server", "") or ""

    def post_go(self, page_url: str, endpoint: str) -> str:
        headers = dict(BROWSER_HEADERS)
        headers.update(HX_HEADERS)
        headers["HX-Current-URL"] = page_url
        headers["Referer"] = page_url
        resp = self.request("POST", endpoint, headers)
        hdrs = getattr(resp, "headers", {}) or {}

        def pick(name: str) -> str:
            try:
                return hdrs.get(name) or ""
            except Exception:
                return ""

        for name in ("HX-Redirect", "hx-redirect", "Location", "location"):
            val = pick(name)
            if val:
                return val
        body = self._text(resp)
        m = DIRECT_RE.search(body)
        if m:
            return m.group(0)
        status = getattr(resp, "status_code", None) or getattr(resp, "status", 0)
        raise ResolveError(f"no redirect returned (HTTP {status})")

    @staticmethod
    def _text(resp) -> str:
        try:
            data = resp.text
            if isinstance(data, str):
                return data
            return data.decode("utf-8", "replace")
        except Exception:
            pass
        try:
            body = resp.read()
            return body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)
        except Exception:
            return ""


def resolve(
    page_url: str,
    transport: _Transport | None = None,
    parse_size: bool = False,
) -> tuple[str, int]:
    """Return ``(direct_url, size_bytes)`` for one share link."""
    if DIRECT_RE.match(page_url):
        return page_url, 0
    tx = transport or _Transport()
    html, _ = tx.get_page(page_url)

    size = 0
    if parse_size:
        m = SIZE_RE.search(html)
        if m:
            size = int(float(m.group(1)) * _UNIT[m.group(2).upper()])

    idm = re.search(r'hx-(?:post|get)="([^"]+)"', html)
    if idm:
        endpoint = urljoin(page_url, idm.group(1))
    else:
        fid = file_id_from(page_url)
        if not fid:
            raise ResolveError("could not find the file id in this link")
        endpoint = urljoin(page_url, f"/f/{fid}/go")

    direct = tx.post_go(page_url, endpoint)
    if not direct:
        raise ResolveError("empty redirect")
    return direct, size


def resolve_many(links: Iterable[Link], gap: float = 0.4) -> None:
    """Resolve share links in place, recording errors per link."""
    tx = _Transport()
    for link in links:
        if link.direct:
            continue
        try:
            link.direct, size = resolve(link.url, tx, parse_size=not link.size_hint)
            if not link.size_hint and size:
                link.size_hint = size
            link.error = ""
        except ResolveError as exc:
            link.error = str(exc)
        time.sleep(gap)
