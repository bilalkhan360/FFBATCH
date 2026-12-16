"""Parallel, resumable download engine.

Design notes:

* A fixed pool of worker threads ("slots") pulls from a shared queue, which
  is what enforces the concurrency cap the user picks in the UI.
* Direct URLs expire, so each slot mints its own fresh URL immediately
  before starting a transfer, and mints again on an expired-link failure.
* Every in-flight file is written to ``<name>.part`` and resumed with a
  Range request; ``.part`` is renamed onto the final name only once the byte
  count matches the server's.
* A sliding-window rate limiter applies an optional global KiB/s cap.
"""

from __future__ import annotations

import os
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

from . import resolver as rf

CHUNK = 256 * 1024
MAX_RETRIES = 4
# a fragmented tunnel only gets through most of the time, so a part needs
# more attempts to be reliable than a plain connection does
TUNNEL_RETRIES = 10
USER_AGENT = rf.BROWSER_HEADERS["User-Agent"]


class Cancelled(Exception):
    pass


def friendly(exc: BaseException) -> str:
    """Turn transport noise into something a person can act on."""
    text = str(exc)
    low = text.lower()
    if "connection was reset" in low or "forcibly closed" in low or "recv failure" in low or "10054" in low:
        return "connection reset - host filtered on this network"
    if "timed out" in low or "10060" in low:
        return "timed out"
    if "name or service not known" in low or "getaddrinfo" in low:
        return "DNS lookup failed"
    if "certificate" in low:
        return "TLS certificate error"
    # curl_cffi reports a cut handshake as "BoringSSL SSL_connect: Connection
    # closed abruptly" - say what it means for this host, not the stack name
    if "ssl_connect" in low or "handshake" in low or "ssl" in low or "tls" in low:
        return "TLS handshake cut - host filtered, use a VPN"
    if "no space" in low:
        return "disk full"
    return text.splitlines()[0][:90] if text else type(exc).__name__


@dataclass
class Task:
    link: rf.Link
    target: str
    total: int = 0
    done: int = 0
    state: str = "queued"  # queued|resolving|running|done|failed|cancelled
    error: str = ""
    speed: float = 0.0
    extra: dict = field(default_factory=dict)

    @property
    def part(self) -> str:
        return self.target + ".part"


class RateLimiter:
    """Shared pacer; ``0`` disables throttling.

    Chunks are 256 KiB, which can be larger than a whole second of budget at
    low caps, so the allowance is allowed to go negative and the caller sleeps
    off the debt. Clamping instead of going negative would deadlock the
    "is there room for this chunk yet" test.
    """

    def __init__(self, kib_per_sec: int) -> None:
        self.rate = max(0, kib_per_sec) * 1024
        self._lock = threading.Lock()
        self._allowance = 0.0
        self._stamp = time.monotonic()

    def _refill(self) -> None:
        now = time.monotonic()
        self._allowance = min(self.rate, self._allowance + (now - self._stamp) * self.rate)
        self._stamp = now

    def consume(self, nbytes: int) -> None:
        if not self.rate:
            return
        with self._lock:
            self._refill()
            self._allowance -= nbytes
            debt = -self._allowance
        while debt > 0:
            time.sleep(min(debt / self.rate, 0.2))
            with self._lock:
                self._refill()
                debt = -self._allowance


class Engine:
    def __init__(
        self,
        on_update: Callable[[Task], None],
        on_log: Callable[[str], None],
        concurrency: int = 2,
        speed_limit_kib: int = 0,
        proxy: str | None = None,
    ) -> None:
        self.on_update = on_update
        self.on_log = on_log
        self.concurrency = max(1, min(12, concurrency))
        self.proxy = proxy
        self.limiter = RateLimiter(speed_limit_kib)
        self._queue: queue.Queue[Task] = queue.Queue()
        self._threads: list[threading.Thread] = []
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._active = 0
        self._active_lock = threading.Lock()
        self._remaining = 0
        self._remaining_lock = threading.Lock()
        self._transport = None
        self.tasks: list[Task] = []
        self.finished = threading.Event()

    # ------------------------------------------------------------------
    @property
    def transport(self):
        if self._transport is None:
            self._transport = rf._Transport(self.proxy)
        return self._transport

    def add(self, tasks: list[Task]) -> None:
        self.tasks.extend(tasks)
        with self._remaining_lock:
            self._remaining += len(tasks)
        for task in tasks:
            self._queue.put(task)

    def pause(self) -> None:
        self._pause.set()

    def resume(self) -> None:
        self._pause.clear()

    def cancel(self) -> None:
        self._stop.set()
        self._pause.clear()

    @property
    def paused(self) -> bool:
        return self._pause.is_set()

    # ------------------------------------------------------------------
    def start(self) -> None:
        self.finished.clear()
        self._stop.clear()
        with self._remaining_lock:
            if self._remaining <= 0:
                self.finished.set()
        for i in range(self.concurrency):
            t = threading.Thread(target=self._worker, name=f"slot-{i}", daemon=True)
            t.start()
            self._threads.append(t)
        threading.Thread(target=self._reaper, daemon=True).start()

    def _reaper(self) -> None:
        while not self._stop.is_set():
            if self.finished.wait(0.2):
                break
        else:
            return
        for t in self._threads:
            if t is not threading.current_thread():
                t.join(timeout=3)

    def _emit(self, task: Task) -> None:
        try:
            self.on_update(task)
        except Exception:
            pass

    # ------------------------------------------------------------------
    def _worker(self) -> None:
        while not self._stop.is_set():
            try:
                task = self._queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if task.state in ("done", "cancelled"):
                self._finish_one()
                continue
            try:
                self._run(task)
            except Cancelled:
                task.state = "cancelled"
                self._emit(task)
            except Exception as exc:  # noqa: BLE001
                task.state = "failed"
                task.error = friendly(exc)
                self.on_log(f"FAILED {task.link.display}: {task.error}")
                self._emit(task)
            finally:
                self._finish_one()

    def _finish_one(self) -> None:
        with self._remaining_lock:
            self._remaining -= 1
            left = self._remaining
        if left <= 0:
            self.finished.set()

    def _wait_if_paused(self) -> None:
        while self._pause.is_set() and not self._stop.is_set():
            time.sleep(0.15)
        if self._stop.is_set():
            raise Cancelled()

    def _mint(self, task: Task) -> str:
        link = task.link
        if link.is_direct:
            return link.url
        tries = TUNNEL_RETRIES if self.proxy else MAX_RETRIES
        for attempt in range(tries):
            self._wait_if_paused()
            try:
                direct, size = rf.resolve(link.url, self.transport, parse_size=True)
                if size and not task.total:
                    task.total = size
                    if not link.size_hint:
                        link.size_hint = size
                return direct
            except rf.ResolveError as exc:
                if attempt == tries - 1:
                    raise
                self.on_log(f"retry {attempt + 1}/{tries - 1} resolving {link.display}: {friendly(exc)}")
                time.sleep(1.5 * (attempt + 1))
        raise rf.ResolveError("unresolvable")

    def _run(self, task: Task) -> None:
        os.makedirs(os.path.dirname(task.target) or ".", exist_ok=True)
        resume_at = os.path.getsize(task.part) if os.path.exists(task.part) else 0

        with self._active_lock:
            self._active += 1
        try:
            tries = TUNNEL_RETRIES if self.proxy else MAX_RETRIES
            for attempt in range(tries):
                self._wait_if_paused()
                if task.state != "running":
                    task.state = "resolving"
                    self._emit(task)
                # always mint fresh: direct URLs expire and a stale one only
                # burns an attempt
                direct = self._mint(task)
                try:
                    self._transfer(task, direct, resume_at)
                    return
                except _LinkExpired as exc:
                    task.link.direct = ""
                    if attempt == tries - 1:
                        raise rf.ResolveError(f"link kept expiring ({exc})")
                    self.on_log(f"link expired for {task.link.display}, asking for a new one")
                except Cancelled:
                    raise
                except Exception as exc:  # network hiccup / truncated body
                    if self._stop.is_set():
                        raise Cancelled()
                    if attempt == tries - 1:
                        raise
                    self.on_log(f"retry {attempt + 1}/{tries - 1} on {task.link.display}: {friendly(exc)}")
                    time.sleep(2 * (attempt + 1))
                resume_at = os.path.getsize(task.part) if os.path.exists(task.part) else 0
        finally:
            with self._active_lock:
                self._active -= 1

class _Stream:
    """Normalises urllib and curl_cffi responses behind one tiny interface."""

    def __init__(self, raw, status: int, headers: dict, curl: bool) -> None:
        self.raw = raw
        self.status = status
        # header names are case-insensitive by spec; the two back ends disagree
        # about casing, so normalise once here
        self.headers = {str(k).lower(): v for k, v in (headers or {}).items()}
        self.curl = curl
        self._buf = b""
        self._gen = raw.iter_content(CHUNK) if curl else None
        self._done = False

    def read(self, n: int) -> bytes:
        if not self.curl:
            return self.raw.read(n)
        while len(self._buf) < n and not self._done:
            try:
                piece = next(self._gen)
            except StopIteration:
                self._done = True
                break
            if piece:
                self._buf += piece
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def close(self) -> None:
        for call in (lambda: self.raw.close(), lambda: self.raw.aclose()):
            try:
                call()
                return
            except Exception:
                continue


def _open(url: str, headers: dict, proxy: str | None = None) -> _Stream:
    """Open a byte stream, preferring curl_cffi's browser fingerprint."""
    proxies = {"http": proxy, "https": proxy} if proxy else None
    try:
        from curl_cffi import requests as cr

        resp = cr.get(
            url, headers=headers, impersonate="chrome", stream=True, timeout=60,
            proxies=proxies,
        )
        return _Stream(resp, resp.status_code, dict(resp.headers), True)
    except ImportError:
        pass
    except Exception as exc:
        if "SSLError" not in type(exc).__name__ and "Connection" not in type(exc).__name__:
            raise

    import urllib.error
    import urllib.request

    req = urllib.request.Request(url, headers=headers)
    if proxy:
        handler = urllib.request.ProxyHandler({"http": proxy, "https": proxy})
        urllib.request.install_opener(urllib.request.build_opener(handler))
    try:
        resp = urllib.request.urlopen(req, timeout=60)
    except urllib.error.HTTPError as exc:
        return _Stream(exc, exc.code, dict(exc.headers or {}), False)
    return _Stream(resp, resp.status, dict(resp.headers), False)


class EngineMethods:
    """Namespace anchor kept for readability of the transfer method below."""


    def _transfer(self, task: Task, url: str, resume_at: int) -> None:
        headers = {
            "User-Agent": USER_AGENT,
            "Accept": "*/*",
            "Referer": "https://fuckingfast.co/",
        }
        if resume_at:
            headers["Range"] = f"bytes={resume_at}-"

        try:
            resp = _open(url, headers, self.proxy)
        except Exception as exc:
            raise IOError(f"connection failed: {exc}")

        if resp.status == 416:  # our .part is already complete
            resp.close()
            if os.path.exists(task.part):
                os.replace(task.part, task.target)
                task.state = "done"
                task.done = task.total or task.done
                self._emit(task)
                return
        if resp.status in (401, 403, 404, 410):
            resp.close()
            raise _LinkExpired(f"HTTP {resp.status}")
        if resp.status >= 400:
            resp.close()
            raise IOError(f"HTTP {resp.status}")

        declared = int(resp.headers.get("content-length") or 0)
        if resp.status == 206:
            span = (resp.headers.get("content-range") or "").split("/")
            if len(span) == 2 and span[1].isdigit():
                task.total = int(span[1])
            mode = "ab"
        else:
            resume_at = 0
            if declared:
                task.total = declared
            mode = "wb"

        task.state = "running"
        task.done = resume_at
        self._emit(task)

        written = resume_at
        window_bytes = 0
        window_start = time.monotonic()
        head = b""

        with open(task.part, mode) as fh:
            while True:
                if self._stop.is_set():
                    raise Cancelled()
                self._wait_if_paused()
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                if len(head) < 12:
                    head += chunk[:12]
                fh.write(chunk)
                written += len(chunk)
                task.done = written
                self.limiter.consume(len(chunk))

                window_bytes += len(chunk)
                elapsed = time.monotonic() - window_start
                if elapsed >= 0.4:
                    task.speed = window_bytes / elapsed
                    window_bytes = 0
                    window_start = time.monotonic()
                    self._emit(task)
        resp.close()

        expected = task.total
        if expected and written < expected:
            raise IOError(f"short read ({written}/{expected} bytes)")
        # The host can answer 200 with an interstitial page instead of bytes;
        # saving that as the .rar looks like success and breaks extraction.
        if not resume_at and _is_markup(head):
            if os.path.exists(task.part):
                os.remove(task.part)
            raise _LinkExpired("got a web page instead of the file")
        os.replace(task.part, task.target)
        task.state = "done"
        task.done = written
        task.total = task.total or written
        task.speed = 0
        self._emit(task)


class _LinkExpired(Exception):
    pass


def _is_markup(head: bytes) -> bool:
    """True when the body starts like an HTML/XML document, not binary."""
    sniff = head.lstrip()[:9].lower()
    return sniff.startswith((b"<!doctype", b"<html", b"<?xml"))


# the transfer method lives in its own namespace block above for readability
Engine._transfer = EngineMethods._transfer
