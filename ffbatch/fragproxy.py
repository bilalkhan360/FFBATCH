"""Local CONNECT proxy that hides the hostname from a network filter.

Some networks block a site by reading the server name out of the TLS
ClientHello. The real server reassembles TCP segments normally, so sending the
handshake one byte per segment keeps the name from ever appearing intact in a
single segment, and the connection itself is untouched.

Measured against this network: fragmenting only the hostname, or splitting the
handshake into a few large chunks, does not work - the filter reassembles
those. Full one-byte fragmentation with a randomised pause between bytes gets
through roughly four times in five, which the engine's retries turn into a
reliable path.

Only the handshake is fragmented; a 2 GB body streams through at full speed.
"""
from __future__ import annotations

import random
import socket
import threading
import time

BUF = 1 << 20
GAP_MIN = 0.0005
GAP_MAX = 0.003


class FragProxy:
    """A CONNECT proxy on 127.0.0.1 that fragments the TLS ClientHello.

    Getting past the filter is probabilistic, so the pause between bytes adapts:
    a handshake the server never answered widens it, a good one narrows it
    back. That keeps slow-but-reliable settings from being paid for nothing.
    """

    def __init__(self, port: int = 0, gap_min: float = GAP_MIN, gap_max: float = GAP_MAX) -> None:
        self.gap_min = gap_min
        self.gap_max = gap_max
        self.scale = 1.0
        self.tried = 0
        self.passed = 0
        self._lock = threading.Lock()
        self._srv = socket.socket()
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", port))
        self._srv.listen(64)
        self.port = self._srv.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, name="frag-proxy", daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._stop.set()
        try:
            self._srv.close()
        except OSError:
            pass

    # ------------------------------------------------------------------
    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._srv.accept()
            except OSError:
                return
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client: socket.socket) -> None:
        up = None
        try:
            head = b""
            while b"\r\n\r\n" not in head:
                chunk = client.recv(4096)
                if not chunk:
                    return
                head += chunk
            parts = head.split(b"\r\n")[0].decode("latin-1").split(" ")
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                client.sendall(b"HTTP/1.1 405 Not Allowed\r\nContent-Length: 0\r\n\r\n")
                return
            host, _, port = parts[1].rpartition(":")
            up = socket.create_connection((host, int(port or 443)), 20)
            client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            with self._lock:
                self.tried += 1
            threading.Thread(target=self._up, args=(client, up), daemon=True).start()
            answered = self._down(up, client)
            with self._lock:
                if answered:
                    self.passed += 1
                    self.scale = max(1.0, self.scale * 0.9)
                else:
                    self.scale = min(8.0, self.scale * 1.6)
        except (OSError, ValueError):
            pass
        finally:
            for s in (client, up):
                if s is not None:
                    try:
                        s.close()
                    except OSError:
                        pass

    def _up(self, client: socket.socket, up: socket.socket) -> None:
        """Client -> server: fragment the handshake, then stream."""
        with self._lock:
            scale = self.scale
        try:
            data = client.recv(BUF)
            if data:
                for i in range(len(data)):
                    up.sendall(data[i:i + 1])
                    time.sleep(random.uniform(self.gap_min, self.gap_max) * scale)
            while True:
                data = client.recv(BUF)
                if not data:
                    break
                up.sendall(data)
        except OSError:
            pass
        finally:
            try:
                up.shutdown(socket.SHUT_WR)
            except OSError:
                pass

    def _down(self, up: socket.socket, client: socket.socket) -> bool:
        """Server -> client. True when the server actually answered."""
        answered = False
        try:
            while True:
                data = up.recv(BUF)
                if not data:
                    break
                answered = True
                client.sendall(data)
        except OSError:
            pass
        finally:
            try:
                client.shutdown(socket.SHUT_WR)
            except OSError:
                pass
        return answered
