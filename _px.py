"""Does the app actually find a proxy and route the run through it?

Stands up a proxy on a port the scanner tries, plus a plain HTTP origin behind
it, then makes direct access fail. Success means the run completes and the
proxy is the only thing that saw the traffic.
"""
import sys, time, socket, threading, socketserver, shutil, select
from pathlib import Path
sys.path.insert(0, '.')
import ffbatch.ui as U
from ffbatch.ui import App
from ffbatch import resolver as rf, net, engine as E

HITS = []
SEEN = []


class Srv(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class OHandler(socketserver.BaseRequestHandler):
    def handle(self):
        data = self.request.recv(8192)
        path = data.split(b" ")[1].decode()
        HITS.append(path)
        if path.endswith("/go"):
            self.request.sendall(b"HTTP/1.1 200 OK\r\n"
                                 b"HX-Redirect: http://origin.test/dl/1\r\n"
                                 b"Content-Length: 0\r\n\r\n")
        elif path.startswith("/f/"):
            body = b'<a hx-post="/f/x/go">D</a>'
            self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
        else:
            body = b"P" * 50000
            self.request.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)


origin = Srv(("127.0.0.1", 0), OHandler)
OP = origin.server_address[1]
threading.Thread(target=origin.serve_forever, daemon=True).start()


def relay(a: socket.socket, b: socket.socket) -> None:
    while True:
        r, _, _ = select.select([a, b], [], [], 8)
        if not r:
            return
        for s in r:
            chunk = s.recv(16384)
            if not chunk:
                return
            (b if s is a else a).sendall(chunk)


class PHandler(socketserver.BaseRequestHandler):
    def handle(self):
        head = b""
        while b"\r\n\r\n" not in head:
            piece = self.request.recv(4096)
            if not piece:
                return
            head += piece
        line = head.split(b"\r\n")[0].decode()
        SEEN.append(line)
        parts = line.split(" ")
        if parts[0] == "CONNECT":
            up = socket.create_connection(("127.0.0.1", OP), 5)
            self.request.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            relay(self.request, up)
            up.close()
            return
        if len(parts) < 2 or not parts[1].startswith("http://"):
            self.request.sendall(b"HTTP/1.1 400 Bad\r\nContent-Length: 0\r\n\r\n")
            return
        path = "/" + parts[1].split("://", 1)[1].split("/", 1)[1]
        rest = head.split(b"\r\n", 1)[1]
        up = socket.create_connection(("127.0.0.1", OP), 5)
        up.sendall(f"{parts[0]} {path} {parts[2]}\r\n".encode() + rest)
        relay(self.request, up)
        up.close()


PROXY_PORT = free_port()
net.CANDIDATE_PORTS = (PROXY_PORT,)
proxy = Srv(("127.0.0.1", PROXY_PORT), PHandler)
threading.Thread(target=proxy.serve_forever, daemon=True).start()

net.detect = lambda: (print("DETECT called ->", PROXY_PORT), f"http://127.0.0.1:{PROXY_PORT}")[1]
net.works = lambda p: p is not None
net.hostname_blocked = lambda: True

OUT = Path("_px_out")
shutil.rmtree(OUT, ignore_errors=True)
app = App()
app.dest_var.set(str(OUT.resolve()))
app.update()
app.insert_links([rf.Link(url="http://origin.test/f/aaa#G.part01.rar",
                          file_id="aaa", label="G.part01.rar", group="G"),
                  rf.Link(url="http://origin.test/f/bbb#G.part02.rar",
                          file_id="bbb", label="G.part02.rar", group="G")])
_rs0 = app._really_start


def _trace(picked, dest, proxy):
    print("REALLY_START proxy:", proxy)
    return _rs0(picked, dest, proxy)


app._really_start = _trace
app.update()
app.start()

for _ in range(400):
    app.update()
    time.sleep(0.05)
    if not app.busy:
        break

print("LOG:", app.log.get("1.0","end").strip()[-300:].replace(chr(10)," | "))
print("proxy saw:", SEEN[:3])
print("origin saw:", HITS[:3])
print("states:", [t.state for t in app.tasks])
print("files:", sorted(p.name for p in OUT.rglob("*.rar")))
print("errors:", [t.error for t in app.tasks if t.error][:2])
app.destroy()
proxy.shutdown()
origin.shutdown()
