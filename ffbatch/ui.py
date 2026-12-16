"""FF Batch - desktop front end."""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import paste as paste_mod
from . import resolver as rf
from .engine import Engine, Task

APP = "FF Batch"
VERSION = "1.0"
CONFIG = Path(os.getenv("APPDATA", Path.home())) / "FFBatch" / "settings.json"

BG = "#16181d"
PANEL = "#1e2128"
PANEL_2 = "#262a33"
EDGE = "#333844"
FG = "#e6e8ec"
MUTED = "#8b93a3"
ACCENT = "#4f8cff"
OK = "#3fb950"
WARN = "#d29922"
BAD = "#f85149"
RUN = "#58a6ff"

CHECKED, UNCHECKED = "\u2611", "\u2610"
BLOCKS = 12


def human(n: float) -> str:
    if not n:
        return "-"
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return "-"


def safe_name(text: str) -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", text)
    text = re.sub(r"\s+", " ", text).strip(" .")
    return text[:150] or "file"


def load_settings() -> dict:
    try:
        return json.loads(CONFIG.read_text("utf-8"))
    except Exception:
        return {}


def save_settings(data: dict) -> None:
    try:
        CONFIG.parent.mkdir(parents=True, exist_ok=True)
        CONFIG.write_text(json.dumps(data, indent=2), "utf-8")
    except Exception:
        pass


class App(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title(f"{APP} {VERSION}")
        self.geometry("1080x720")
        self.minsize(900, 600)
        self.configure(bg=BG)

        cfg = load_settings()
        self.dest_var = tk.StringVar(value=cfg.get("dest") or str(Path.home() / "Downloads"))
        self.conc_var = tk.IntVar(value=int(cfg.get("concurrency", 3)))
        self.limit_var = tk.IntVar(value=int(cfg.get("limit", 0)))
        self.source_var = tk.StringVar()
        self.status_var = tk.StringVar(value="Ready")

        self.tasks: list[Task] = []
        self.rows: dict[str, Task] = {}
        self.engine: Engine | None = None
        self.events: queue.Queue = queue.Queue()
        self.busy = False
        self._frag = None  # handshake tunnel, kept alive for the whole run
        self._build_style()
        self._build_ui()
        self._poll()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    # ------------------------------------------------------------------ style
    def _build_style(self) -> None:
        s = ttk.Style(self)
        try:
            s.theme_use("clam")
        except tk.TclError:
            pass
        s.configure(".", background=BG, foreground=FG, fieldbackground=PANEL_2,
                    bordercolor=EDGE, lightcolor=EDGE, darkcolor=EDGE, font=("Segoe UI", 9))
        s.configure("TFrame", background=BG)
        s.configure("Panel.TFrame", background=PANEL)
        s.configure("TLabel", background=BG, foreground=FG)
        s.configure("Muted.TLabel", background=BG, foreground=MUTED)
        s.configure("Head.TLabel", background=BG, foreground=FG, font=("Segoe UI Semibold", 15))
        s.configure("TButton", background=PANEL_2, foreground=FG, borderwidth=1, padding=(10, 6))
        s.map("TButton", background=[("active", EDGE), ("disabled", PANEL)],
              foreground=[("disabled", MUTED)])
        s.configure("Go.TButton", background=ACCENT, foreground="#ffffff",
                    font=("Segoe UI Semibold", 9), padding=(14, 7))
        s.map("Go.TButton", background=[("active", "#3d78e6"), ("disabled", "#2b3a55")])
        s.configure("Entry.TEntry", fieldbackground=PANEL_2, foreground=FG,
                    insertcolor=FG, borderwidth=1, padding=6)
        s.configure("TSpinbox", fieldbackground=PANEL_2, foreground=FG,
                    arrowcolor=FG, borderwidth=1, padding=4)
        s.configure("TCheckbutton", background=BG, foreground=FG)
        s.map("TCheckbutton", background=[("active", BG)])
        s.configure("Treeview", background=PANEL, fieldbackground=PANEL, foreground=FG,
                    rowheight=26, borderwidth=0)
        s.configure("Treeview.Heading", background=PANEL_2, foreground=MUTED,
                    relief="flat", font=("Segoe UI Semibold", 9))
        s.map("Treeview.Heading", background=[("active", EDGE)])
        s.map("Treeview", background=[("selected", "#2d3a52")],
              foreground=[("selected", FG)])
        s.configure("TProgressbar", background=ACCENT, troughcolor=PANEL_2,
                    borderwidth=0, thickness=6)
        s.configure("Vertical.TScrollbar", background=PANEL_2, troughcolor=BG,
                    arrowcolor=MUTED, borderwidth=0)
        s.configure("TSeparator", background=EDGE)

    # ------------------------------------------------------------------- ui
    def _build_ui(self) -> None:
        root = ttk.Frame(self, padding=16)
        root.pack(fill="both", expand=True)

        head = ttk.Frame(root)
        head.pack(fill="x")
        ttk.Label(head, text="FF Batch", style="Head.TLabel").pack(side="left")
        ttk.Label(head, text="  fuckingfast.co  ·  FitGirl pastes  ·  parallel & resumable",
                  style="Muted.TLabel").pack(side="left", pady=(6, 0))

        # --- source ---------------------------------------------------
        src = ttk.Frame(root)
        src.pack(fill="x", pady=(14, 0))
        ttk.Label(src, text="FitGirl paste or links").pack(anchor="w")
        row = ttk.Frame(src)
        row.pack(fill="x", pady=(4, 0))
        entry = ttk.Entry(row, textvariable=self.source_var, style="Entry.TEntry")
        entry.pack(side="left", fill="x", expand=True)
        entry.bind("<Return>", lambda e: self.load_source())
        self.btn_load = ttk.Button(row, text="Load", command=self.load_source)
        self.btn_load.pack(side="left", padx=(6, 0))
        ttk.Button(row, text="Batch paste\u2026", command=self.paste_dialog).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="Clipboard", command=self.from_clipboard).pack(side="left", padx=(6, 0))
        ttk.Button(row, text="File\u2026", command=self.from_file).pack(side="left", padx=(6, 0))

        # --- destination + options ------------------------------------
        opts = ttk.Frame(root)
        opts.pack(fill="x", pady=(10, 0))
        ttk.Label(opts, text="Save to").pack(anchor="w")
        drow = ttk.Frame(opts)
        drow.pack(fill="x", pady=(4, 0))
        ttk.Entry(drow, textvariable=self.dest_var, style="Entry.TEntry").pack(
            side="left", fill="x", expand=True)
        ttk.Button(drow, text="Browse\u2026", command=self.pick_dest).pack(side="left", padx=(6, 0))

        tune = ttk.Frame(opts)
        tune.pack(fill="x", pady=(8, 0))
        ttk.Label(tune, text="Parallel parts").pack(side="left")
        ttk.Spinbox(tune, from_=1, to=8, width=4, textvariable=self.conc_var,
                    style="TSpinbox").pack(side="left", padx=(6, 18))
        ttk.Label(tune, text="Speed cap (KiB/s, 0 = off)").pack(side="left")
        ttk.Spinbox(tune, from_=0, to=999999, increment=256, width=8,
                    textvariable=self.limit_var, style="TSpinbox").pack(side="left", padx=(6, 18))
        self.hint = ttk.Label(tune, text="", style="Muted.TLabel")
        self.hint.pack(side="left")

        # --- toolbar --------------------------------------------------
        bar = ttk.Frame(root)
        bar.pack(fill="x", pady=(14, 8))
        self.btn_start = ttk.Button(bar, text="Start", style="Go.TButton", command=self.start)
        self.btn_start.pack(side="left")
        self.btn_pause = ttk.Button(bar, text="Pause", command=self.toggle_pause, state="disabled")
        self.btn_pause.pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Stop", command=self.stop).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Retry failed", command=self.retry_failed).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="All / none", command=self.toggle_all).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Clear list", command=self.clear).pack(side="left", padx=(6, 0))
        ttk.Button(bar, text="Check connection", command=self.check_net).pack(side="right", padx=(0, 6))
        ttk.Button(bar, text="Open folder", command=self.open_folder).pack(side="right")

        # --- table ----------------------------------------------------
        wrap = ttk.Frame(root)
        wrap.pack(fill="both", expand=True)
        cols = ("sel", "name", "size", "prog", "speed", "state")
        self.tree = ttk.Treeview(wrap, columns=cols, show="headings", selectmode="browse")
        for col, text, width, anchor, stretch in (
            ("sel", "\u2713", 34, "center", False),
            ("name", "File", 430, "w", True),
            ("size", "Size", 90, "e", False),
            ("prog", "Progress", 150, "w", False),
            ("speed", "Speed", 90, "e", False),
            ("state", "Status", 130, "w", False),
        ):
            self.tree.heading(col, text=text, command=lambda c=col: self.sort_by(c))
            self.tree.column(col, width=width, anchor=anchor, stretch=stretch)
        self.tree.tag_configure("done", foreground=OK)
        self.tree.tag_configure("failed", foreground=BAD)
        self.tree.tag_configure("running", foreground=RUN)
        self.tree.tag_configure("off", foreground=MUTED)
        self.tree.bind("<Button-1>", self.on_click)
        self.tree.bind("<space>", lambda e: self.toggle_row(self.tree.focus()))
        self.tree.bind("<Double-1>", self.on_double)
        self.tree.bind("<Button-3>", self.on_right)

        vs = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=vs.set)
        self.tree.pack(side="left", fill="both", expand=True)
        vs.pack(side="right", fill="y")

        self.menu = tk.Menu(self, tearoff=0, bg=PANEL_2, fg=FG,
                            activebackground=ACCENT, activeforeground="#fff", bd=0)
        self.menu.add_command(label="Copy share link", command=self.copy_share)
        self.menu.add_command(label="Copy direct link", command=self.copy_direct)
        self.menu.add_command(label="Open destination", command=self.open_folder)

        # --- footer + log (packed before the table so they always get room) --
        self.log = tk.Text(root, height=4, bg=PANEL, fg=MUTED, bd=0, wrap="word",
                           font=("Consolas", 8), insertbackground=FG)
        self.log.pack(side="bottom", fill="x", pady=(8, 0))
        self.log.configure(state="disabled")

        foot = ttk.Frame(root)
        foot.pack(side="bottom", fill="x", pady=(10, 0))
        self.total_bar = ttk.Progressbar(foot, mode="determinate", maximum=100)
        self.total_bar.pack(fill="x")
        line = ttk.Frame(foot)
        line.pack(fill="x", pady=(6, 0))
        ttk.Label(line, textvariable=self.status_var, style="Muted.TLabel").pack(side="left")

        entry.focus_set()

    # ------------------------------------------------------------- helpers
    def say(self, text: str, _retry: bool = True) -> None:
        """Append to the log. Safe from a worker thread.

        Widget access from a non-Tk thread raises "main thread is not in main
        loop", so fall back to queueing it through the event pump.
        """
        stamp = __import__("time").strftime("%H:%M:%S")
        try:
            self.log.configure(state="normal")
            self.log.insert("end", f"{stamp}  {text}\n")
            self.log.see("end")
            self.log.configure(state="disabled")
        except RuntimeError:
            if _retry:
                self.events.put(("log", text))

    def set_status(self, text: str) -> None:
        self.status_var.set(text)

    # -------------------------------------------------------------- loading
    def load_source(self) -> None:
        self.handle_text(self.source_var.get())

    def load_paste(self, url: str) -> None:
        self.btn_load.configure(state="disabled")
        self.set_status("Decrypting paste\u2026")

        def work() -> None:
            try:
                text = paste_mod.decrypt_paste(url)
                text = paste_mod.markdown_to_text(text)
                links = rf.parse_links(text)
                self.events.put(("links", links))
            except Exception as exc:  # noqa: BLE001
                self.events.put(("error", f"Paste failed: {exc}"))
            finally:
                self.events.put(("btn", None))

        threading.Thread(target=work, daemon=True).start()

    def from_clipboard(self) -> None:
        try:
            self.handle_text(self.clipboard_get())
        except tk.TclError:
            self.say("clipboard is empty")

    def from_file(self) -> None:
        path = filedialog.askopenfilename(
            title="Link list", filetypes=[("Text", "*.txt"), ("All", "*.*")])
        if not path:
            return
        try:
            self.handle_text(Path(path).read_text("utf-8", "replace"))
        except OSError as exc:
            messagebox.showerror(APP, str(exc))

    def paste_dialog(self) -> None:
        top = tk.Toplevel(self)
        top.title("Batch paste")
        top.configure(bg=BG)
        top.geometry("640x420")
        top.transient(self)
        ttk.Label(top, text="One link per line \u2014 share links or direct dl.fuckingfast.co links",
                  style="Muted.TLabel").pack(anchor="w", padx=14, pady=(14, 6))
        box = tk.Text(top, bg=PANEL_2, fg=FG, bd=0, insertbackground=FG, wrap="none",
                      font=("Consolas", 9))
        box.pack(fill="both", expand=True, padx=14)
        box.focus_set()

        def apply() -> None:
            self.handle_text(box.get("1.0", "end"))
            top.destroy()

        bar = ttk.Frame(top)
        bar.pack(fill="x", padx=14, pady=12)
        ttk.Button(bar, text="Add", style="Go.TButton", command=apply).pack(side="right")
        ttk.Button(bar, text="Cancel", command=top.destroy).pack(side="right", padx=(0, 6))

    def handle_text(self, raw: str) -> None:
        """Every entry point accepts the same input: a paste link or raw links."""
        raw = raw.strip()
        if not raw:
            return
        if paste_mod.looks_like_paste(raw) and "#" in raw:
            self.load_paste(raw)
        else:
            self.add_link_text(raw)

    def add_link_text(self, text: str) -> None:
        links = rf.parse_links(paste_mod.markdown_to_text(text))
        if not links:
            if text.strip():
                self.say("no fuckingfast links found in that text")
            return
        self.insert_links(links)

    def insert_links(self, links: list[rf.Link]) -> None:
        known = {(t.link.url) for t in self.tasks}
        added = 0
        for link in links:
            if link.url in known:
                continue
            name = safe_name(link.label or link.file_id or "file.bin")
            target = str(Path(self.dest_var.get()) / safe_name(link.group) / name)
            task = Task(link=link, target=target)
            if os.path.exists(target):
                task.state = "done"
                task.done = os.path.getsize(target)
                task.total = task.done
            self.tasks.append(task)
            self._row(task)
            added += 1
        if added:
            self.say(f"added {added} link(s)")
            self.refresh_totals()
        self.source_var.set("")

    def _row(self, task: Task) -> None:
        iid = self.tree.insert("", "end", values=(CHECKED, task.link.display, "-", "", "", "queued"))
        self.rows[iid] = task
        task.extra["iid"] = iid
        if task.state == "done":
            self.paint(task)

    def paint(self, task: Task) -> None:
        iid = task.extra.get("iid")
        if not iid or not self.tree.exists(iid):
            return
        pct = (task.done / task.total * 100) if task.total else 0
        filled = int(round(pct / 100 * BLOCKS))
        bar = "\u2588" * filled + "\u2591" * (BLOCKS - filled)
        speed = human(task.speed) + "/s" if task.speed else ""
        state = {"queued": "queued", "resolving": "getting link\u2026", "running": "downloading",
                 "done": "done", "failed": task.error or "failed",
                 "cancelled": "stopped"}.get(task.state, task.state)
        tag = {"done": "done", "failed": "failed", "running": "running",
               "cancelled": "off"}.get(task.state, "")
        self.tree.item(iid, values=(
            CHECKED if task.extra.get("on", True) else UNCHECKED,
            task.link.display,
            human(task.total) if task.total else "-",
            f"{bar} {pct:.0f}%" if task.state in ("running", "done") else (bar + "  0%" if task.total else ""),
            speed,
            state,
        ), tags=(tag,) if tag else ())

    # ------------------------------------------------------------- painting
    def refresh_totals(self) -> None:
        active = [t for t in self.tasks if t.extra.get("on", True)]
        total = sum(t.total for t in active)
        done = sum(t.done for t in active)
        pct = (done / total * 100) if total else 0
        self.total_bar["value"] = pct
        counts = {}
        for t in active:
            counts[t.state] = counts.get(t.state, 0) + 1
        speed = sum(t.speed for t in active if t.state == "running")
        bits = [f"{len(active)} selected"]
        if total:
            bits.append(f"{human(done)} / {human(total)} ({pct:.0f}%)")
        if speed:
            bits.append(human(speed) + "/s")
        if counts.get("done"):
            bits.append(f"{counts['done']} done")
        if counts.get("failed"):
            bits.append(f"{counts['failed']} failed")
        self.set_status("  ·  ".join(bits))
        self.hint.configure(text=f"~{human(total)} total" if total else "")

    # -------------------------------------------------------------- actions
    def pick_dest(self) -> None:
        path = filedialog.askdirectory(initialdir=self.dest_var.get() or str(Path.home()))
        if path:
            self.dest_var.set(path)

    def toggle_row(self, iid: str) -> None:
        task = self.rows.get(iid)
        if not task:
            return
        task.extra["on"] = not task.extra.get("on", True)
        if task.extra["on"]:
            self.tree.item(iid, tags=())
        self.paint(task)
        self.refresh_totals()

    def toggle_all(self) -> None:
        want = any(not t.extra.get("on", True) for t in self.tasks)
        for t in self.tasks:
            t.extra["on"] = want
            self.paint(t)
        self.refresh_totals()

    def on_click(self, event) -> None:
        if self.tree.identify_region(event.x, event.y) != "cell":
            return
        if self.tree.identify_column(event.x) == "#1":
            self.toggle_row(self.tree.identify_row(event.y))

    def on_double(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        task = self.rows.get(iid)
        if task and task.state == "done":
            subprocess.Popen(["explorer", "/select,", task.target])

    def on_right(self, event) -> None:
        iid = self.tree.identify_row(event.y)
        if not iid:
            return
        self.tree.selection_set(iid)
        self.menu.tk_popup(event.x_root, event.y_root)

    def copy_share(self) -> None:
        sel = self.tree.selection()
        if sel and sel[0] in self.rows:
            self.clipboard_clear()
            self.clipboard_append(self.rows[sel[0]].link.url)
            self.say("share link copied")

    def copy_direct(self) -> None:
        sel = self.tree.selection()
        if sel and sel[0] in self.rows:
            direct = self.rows[sel[0]].link.direct
            if direct:
                self.clipboard_clear()
                self.clipboard_append(direct)
                self.say("direct link copied")
            else:
                self.say("no direct link yet - start the download first")

    def open_folder(self) -> None:
        dest = Path(self.dest_var.get())
        dest.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(["explorer", str(dest)])

    def check_net(self) -> None:
        self.say("checking network path to fuckingfast.co\u2026")

        def work() -> None:
            from . import doctor

            def step(s):
                self.events.put(("log", f"  {'ok  ' if s.ok else 'FAIL'} {s.name}: {s.detail}"))

            try:
                report = doctor.check(step)
                self.events.put(("log", report.verdict))
                if not report.ok:
                    self.events.put(("doctor", report.verdict))
            except Exception as exc:  # noqa: BLE001
                self.events.put(("log", f"check failed: {exc}"))

        threading.Thread(target=work, daemon=True).start()

    def sort_by(self, col: str) -> None:
        if col == "name":
            self.tasks.sort(key=lambda t: rf.natural_key(t.link.display))
        elif col == "size":
            self.tasks.sort(key=lambda t: t.total, reverse=True)
        elif col == "state":
            self.tasks.sort(key=lambda t: t.state)
        else:
            return
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self.rows.clear()
        for task in self.tasks:
            task.extra["iid"] = None
            self._row(task)
            self.paint(task)

    # ------------------------------------------------------------- run/stop
    def start(self) -> None:
        if self.busy:
            return
        picked = [t for t in self.tasks if t.extra.get("on", True) and t.state != "done"]
        if not picked:
            messagebox.showinfo(APP, "Nothing to download. Load links first, or untick nothing.")
            return
        dest = Path(self.dest_var.get())
        try:
            dest.mkdir(parents=True, exist_ok=True)
            probe = dest / ".ffbatch"
            probe.write_text("", "utf-8")
        except OSError as exc:
            messagebox.showerror(APP, f"Cannot write to {dest}\n{exc}")
            return

        self.btn_start.configure(state="disabled")
        self.busy = True  # claims the run for the duration of the probe
        self.set_status("checking network\u2026")
        self.say("checking network before starting\u2026")
        threading.Thread(target=lambda: self._preflight(picked, dest), daemon=True).start()

    def _preflight(self, picked: list[Task], dest: Path) -> None:
        """Find a working route first, so 76 rows do not all fail."""
        from ffbatch import net

        try:
            proxy, frag, note = net.find_path()
            self.events.put(("log", note))
            if proxy is None and frag is None and note != "direct connection":
                self.events.put(("preflight_failed", net.explain(net.hostname_blocked())))
                return
            # the tunnel must outlive the probe or every download dies
            self._frag = frag
            self.events.put(("preflight_ok", (picked, dest, proxy)))
        except Exception as exc:  # noqa: BLE001
            # Never leave the run claimed because the probe itself blew up.
            self.events.put(("log", f"network check failed ({exc}) - starting anyway"))
            self.events.put(("preflight_ok", (picked, dest, None)))

    def _really_start(self, picked: list[Task], dest: Path, proxy: str | None) -> None:
        for iid in self.tree.get_children():
            self.tree.item(iid, tags=())
        for task in picked:
            task.state = "queued"
            task.error = ""
            task.speed = 0
            self.paint(task)

        self.busy = True
        self.btn_start.configure(state="disabled")
        self.btn_pause.configure(state="normal", text="Pause")
        self.engine = Engine(
            on_update=lambda t: self.events.put(("task", t)),
            on_log=lambda m: self.events.put(("log", m)),
            concurrency=self.conc_var.get(),
            speed_limit_kib=self.limit_var.get(),
            proxy=proxy,
        )
        self.engine.add(picked)
        self.engine.start()
        self.say(f"started {len(picked)} part(s) with {self.conc_var.get()} parallel slot(s)")
        save_settings({"dest": str(dest), "concurrency": self.conc_var.get(),
                       "limit": self.limit_var.get()})

    def force_start(self) -> None:
        """Start anyway, for when the probe is wrong but downloads work."""
        picked = [t for t in self.tasks if t.extra.get("on", True) and t.state != "done"]
        if picked:
            self._really_start(picked, Path(self.dest_var.get()), None)

    def toggle_pause(self) -> None:
        if not self.engine:
            return
        if self.engine.paused:
            self.engine.resume()
            self.btn_pause.configure(text="Pause")
            self.say("resumed")
        else:
            self.engine.pause()
            self.btn_pause.configure(text="Resume")
            self.say("paused")

    def stop(self) -> None:
        if self.engine:
            self.engine.cancel()
            self.say("stopping\u2026")

    def retry_failed(self) -> None:
        failed = [t for t in self.tasks if t.state in ("failed", "cancelled")]
        if not failed:
            self.say("nothing failed")
            return
        for task in failed:
            task.state = "queued"
            task.error = ""
            task.link.direct = ""
            self.paint(task)
        if not self.busy:
            self.start()

    def clear(self) -> None:
        if self.busy:
            messagebox.showinfo(APP, "Stop the download before clearing.")
            return
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        self.tasks.clear()
        self.rows.clear()
        self.refresh_totals()
        self.say("list cleared")

    # --------------------------------------------------------------- events
    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "task":
                    self.paint(payload)
                    self.refresh_totals()
                elif kind == "log":
                    self.say(payload)
                elif kind == "links":
                    self.insert_links(payload)
                    self.set_status("links loaded")
                elif kind == "error":
                    self.say(payload)
                    messagebox.showerror(APP, payload)
                elif kind == "doctor":
                    messagebox.showwarning(APP, payload)
                elif kind == "preflight_failed":
                    self.busy = False  # probe is over; release the run
                    self.btn_start.configure(state="normal")
                    self.set_status("not reachable - see the message")
                    self.say(payload)
                    if messagebox.askyesno(
                        APP,
                        payload + "\n\nStart anyway?",
                    ):
                        self.force_start()
                    else:
                        self.btn_pause.configure(state="disabled", text="Pause")
                elif kind == "preflight_ok":
                    picked, dest, proxy = payload
                    self._really_start(picked, dest, proxy)
                elif kind == "btn":
                    self.btn_load.configure(state="normal")
        except queue.Empty:
            pass

        if self.engine and self.busy and self.engine.finished.is_set():
            self.busy = False
            self.btn_start.configure(state="normal")
            self.btn_pause.configure(state="disabled", text="Pause")
            done = sum(1 for t in self.tasks if t.state == "done")
            failed = sum(1 for t in self.tasks if t.state == "failed")
            self.say(f"finished - {done} done, {failed} failed")
            if self.engine:
                self.engine = None
        self.after(120, self._poll)

    def _on_close(self) -> None:
        if self.busy:
            if not messagebox.askokcancel(APP, "A download is running. Stop and quit?"):
                return
            if self.engine:
                self.engine.cancel()
        save_settings({"dest": self.dest_var.get(), "concurrency": self.conc_var.get(),
                       "limit": self.limit_var.get()})
        self.destroy()


def selftest() -> int:
    """Headless check that the bundled crypto + HTTP stack is intact."""
    import tempfile

    ok = True
    try:
        from . import paste as _p

        sample = "https://example.com/?deadbeef#key"
        assert _p.looks_like_paste(sample)
        print("paste: ok")
    except Exception as exc:  # noqa: BLE001
        print("paste: FAIL", exc)
        ok = False
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401

        print("crypto: ok")
    except Exception as exc:  # noqa: BLE001
        print("crypto: FAIL", exc)
        ok = False
    try:
        from curl_cffi import requests  # noqa: F401

        print("curl_cffi: ok")
    except Exception as exc:  # noqa: BLE001
        print("curl_cffi: FAIL", exc)
        ok = False
    try:
        from .fragproxy import FragProxy

        probe = FragProxy()
        assert probe.port > 0
        probe.close()
        print("tunnel: ok")
    except Exception as exc:  # noqa: BLE001
        print("tunnel: FAIL", exc)
        ok = False
    try:
        from . import resolver as _r

        links = _r.parse_links("https://fuckingfast.co/abc123#Game.part01.rar")
        assert links and links[0].file_id == "abc123" and links[0].group == "Game"
        print("parse: ok")
    except Exception as exc:  # noqa: BLE001
        print("parse: FAIL", exc)
        ok = False
    try:
        with tempfile.TemporaryDirectory() as d:
            print("writable:", d and "ok")
    except Exception as exc:  # noqa: BLE001
        print("temp: FAIL", exc)
        ok = False
    print("RESULT", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main() -> None:
    if "--selftest" in sys.argv:
        raise SystemExit(selftest())
    if os.name == "nt":
        try:
            import ctypes

            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    App().mainloop()


if __name__ == "__main__":
    main()
