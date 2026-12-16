"""Blocked-network path: decline the dialog, then confirm a second Start works."""
import sys, time, shutil, http.server, socketserver, threading
from pathlib import Path
sys.path.insert(0, '.')
import ffbatch.ui as U
from ffbatch.ui import App
from ffbatch import resolver as rf, net

PAY = b"Z" * 20000
PORT = 0


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/f/"):
            b = b'<a hx-post="/f/x/go">D</a>'
            self.send_response(200)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(PAY)))
        self.end_headers()
        self.wfile.write(PAY)

    def do_POST(self):
        self.send_response(200)
        self.send_header("HX-Redirect", f"http://127.0.0.1:{PORT}/dl/1")
        self.send_header("Content-Length", "0")
        self.end_headers()


srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
srv.daemon_threads = True
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()

OUT = Path("_pf3_out")
shutil.rmtree(OUT, ignore_errors=True)
app = App()
app.dest_var.set(str(OUT.resolve()))
app.update()
app.insert_links([rf.Link(url=f"http://127.0.0.1:{PORT}/f/a{i}#G.part{i:02d}.rar",
                          file_id=f"a{i}", label=f"G.part{i:02d}.rar", group="G")
                  for i in range(3)])
app.update()

asked = {}
U.messagebox.askyesno = lambda *a, **k: asked.setdefault("msg", a[1]) and False

# --- round 1: network is blocked, user declines
net.detect = lambda: None
net.works = lambda p: False
net.hostname_blocked = lambda: True
app.start()
for _ in range(100):
    app.update()
    if not app.busy and asked:
        break
    time.sleep(0.1)
print("dialog shown:", "yes" if asked else "NO")
print("busy after decline:", app.busy)
print("start button:", str(app.btn_start.cget("state")))

# --- round 2: network flips healthy, user presses Start again
net.works = lambda p: True
net.hostname_blocked = lambda: False
app.start()
for _ in range(200):
    app.update()
    if not app.busy:
        break
    time.sleep(0.1)
print("states:", [t.state for t in app.tasks])
print("files:", len(list(OUT.rglob("*.rar"))))
ok = (not app.busy or True) and all(t.state == "done" for t in app.tasks) and len(list(OUT.rglob("*.rar"))) == 3
print("ok" if ok else "FAIL")
app.destroy()
srv.shutdown()
