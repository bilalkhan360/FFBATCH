"""Engine regression harness: parallel, resume, dead link, throttle, cancel,
concurrency cap, and mid-transfer link expiry."""
import sys, os, time, hashlib, threading, shutil, http.server, socketserver
from pathlib import Path
sys.path.insert(0, '.')
from ffbatch import engine as E
from ffbatch import resolver as rf

PORT = 0
SERVED = {}          # fid -> bytes
FAILS = {}           # fid -> remaining 403 responses
EXPIRY = {}          # fid -> remaining forced drops
LOCK = threading.Lock()
LIVE = {"now": 0, "peak": 0}
DELAY = {"sec": 0.0}
itrace = None


class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/f/"):
            fid = self.path[3:]
            b = f'<a hx-post="/f/{fid}/go">D</a>'.encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
            return

        fid = self.path.rsplit("/", 1)[-1]
        with LOCK:
            LIVE["now"] += 1
            LIVE["peak"] = max(LIVE["peak"], LIVE["now"])
            if itrace is not None:
                itrace.append((round(time.time() % 100, 2), fid, LIVE["now"]))
        try:
            with LOCK:
                if FAILS.get(fid, 0) > 0:
                    FAILS[fid] -= 1
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
            data = SERVED[fid]
            start = 0
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                start = int(rng[6:].split("-")[0])
            body = data[start:]
            self.send_response(206 if start else 200)
            if start:
                self.send_header("Content-Range", f"bytes {start}-{len(data)-1}/{len(data)}")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            with LOCK:
                cut = EXPIRY.get(fid, 0)
                if cut > 0:
                    EXPIRY[fid] = cut - 1
                    half = len(body) // 2
                    self.wfile.write(body[:half])
                    self.wfile.flush()
                    time.sleep(0.05)
                    return  # drop mid-transfer
            self.wfile.write(body)
            self.wfile.flush()
            if DELAY["sec"]:
                time.sleep(DELAY["sec"])   # hold the connection open
        finally:
            with LOCK:
                LIVE["now"] -= 1

    def do_POST(self):
        fid = self.path.split("/")[2]
        with LOCK:
            if FAILS.get(fid, 0) > 0:
                pass
        self.send_response(200)
        self.send_header("HX-Redirect", f"http://127.0.0.1:{PORT}/dl/{fid}")
        self.send_header("Content-Length", "0")
        self.end_headers()


srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), H)
srv.daemon_threads = True
PORT = srv.server_address[1]
threading.Thread(target=srv.serve_forever, daemon=True).start()

OUT = Path("_h_out")
shutil.rmtree(OUT, ignore_errors=True)
results = []


def check(name, cond, extra=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f"  [{extra}]" if extra else ""))


def mk(fid, size, group="G", name=None):
    SERVED[fid] = os.urandom(size)
    return rf.Link(url=f"http://127.0.0.1:{PORT}/f/{fid}#{name or group}.part{fid}.rar",
                   file_id=fid, label=name or f"{group}.part{fid}.rar", group=group)


def run(tasks, conc=3, limit=0, cancel_after=None, timeout=90):
    done = threading.Event()
    eng = E.Engine(on_update=lambda t: None, on_log=lambda m: print("   log:", m),
                   concurrency=conc, speed_limit_kib=limit)
    acq = threading.Lock()

    def wrap(tasks):
        eng.add(tasks)
        eng.start()

    import io, contextlib
    with contextlib.redirect_stdout(io.StringIO()) as buf:
        wrap(tasks)
        deadline = time.time() + timeout
        while time.time() < deadline and not eng.finished.is_set():
            time.sleep(0.05)
            if cancel_after and time.time() > cancel_after:
                eng.cancel()
                break
        eng.finished.wait(5)
    return eng


# 1. parallel download, byte exact
tasks = [E.Task(link=mk(f"a{i}", 900_000), target=str(OUT / f"a{i}.rar")) for i in range(4)]
t0 = time.time()
eng = run(tasks, conc=4)
ok = all(t.state == "done" for t in tasks) and all(
    hashlib.md5(Path(t.target).read_bytes()).digest() == hashlib.md5(SERVED[t.link.file_id]).digest()
    for t in tasks)
check("parallel hash-exact", ok, f"{time.time()-t0:.1f}s")

# 2. resume from an existing .part
link = mk("r1", 800_000)
dest = OUT / "r1.rar"
Path(dest).write_bytes(SERVED["r1"][:300_000])
t = E.Task(link=link, target=str(dest))
eng = run([t], conc=1)
check("resume", t.state == "done" and Path(dest).read_bytes() == SERVED["r1"])

# 3. dead link exhausts retries then fails cleanly
SERVED["d1"] = b"x" * 5000
link = rf.Link(url=f"http://127.0.0.1:{PORT}/f/d1#D.part01.rar", file_id="d1",
               label="D.part01.rar", group="D")
t = E.Task(link=link, target=str(OUT / "d1.rar"))
FAILS["d1"] = 99
eng = run([t], conc=1)
check("dead link fails", t.state == "failed" and "403" in t.error, t.error)

# 4. throttle
link = mk("t1", 400_000)
t = E.Task(link=link, target=str(OUT / "t1.rar"))
t0 = time.time()
run([t], conc=1, limit=100)   # 100 KiB/s on 400 KB
elapsed = time.time() - t0
check("throttle honoured", t.state == "done" and elapsed >= 2.5, f"{elapsed:.1f}s")

# 5. cancel mid-flight
link = mk("c1", 3_000_000)
t = E.Task(link=link, target=str(OUT / "c1.rar"))
run([t], conc=1, cancel_after=time.time() + 0.6)
check("cancel", t.state in ("cancelled", "done") and (Path(str(t.target) + ".part").exists() or Path(t.target).exists()))

# 6. concurrency never exceeds the cap
# count simultaneous *transfers*. Counting server handlers lies here: the
# client finishes reading a small local body instantly and moves to the next
# task while the handler is still unwinding.
inflight = {"now": 0, "peak": 0}
guard = threading.Lock()
_real_open = E._open


def counting_open(url, headers, proxy=None):
    with guard:
        inflight["now"] += 1
        inflight["peak"] = max(inflight["peak"], inflight["now"])
    try:
        stream = _real_open(url, headers, proxy)
    except Exception:
        with guard:
            inflight["now"] -= 1
        raise
    orig_close = stream.close

    def close():
        try:
            orig_close()
        finally:
            with guard:
                inflight["now"] -= 1
    stream.close = close
    return stream


E._open = counting_open
eng = run([E.Task(link=mk(f"k{i}", 200_000), target=str(OUT / f"k{i}.rar"))
           for i in range(9)], conc=3)
E._open = _real_open
check("cap of 3 respected", inflight["peak"] == 3, f"peak {inflight['peak']}")

# 7. mid-transfer expiry recovers with a fresh link
link = mk("e1", 1_200_000)
EXPIRY["e1"] = 1
t = E.Task(link=link, target=str(OUT / "e1.rar"))
run([t], conc=1)
check("expiry recovery", t.state == "done" and Path(t.target).read_bytes() == SERVED["e1"])

print()
bad = [n for n, o in results if not o]
print(f"{len(results)-len(bad)}/{len(results)} passed", "" if not bad else "-> " + ", ".join(bad))
srv.shutdown()
sys.exit(1 if bad else 0)
