"""Windows front end (Tkinter)."""
from __future__ import annotations

import asyncio
import logging
import os
import queue
import threading
import time
import tkinter as tk
import traceback
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from . import __version__
from . import state as st
from .browser import ensure_chrome
from .config import APP_DIR, CONFIG_PATH, Config
from .pipeline import Pipeline, dump_open_pages
from .prompts import load_prompts

log = logging.getLogger("flowauto")

STATUS_TEXT = {
    st.PENDING: "Pending", st.GENERATING: "Generating", st.RAW_READY: "Waiting for cleanup",
    st.CLEANING: "Removing watermark", st.DONE: "Done", st.FAILED: "Failed", st.SKIPPED: "Skipped",
}
METHOD_LABELS = {
    "local": "Veo mark, on this PC (ffmpeg)",
    "website": "geminiwatermarkremover.io",
}
STATUS_COLORS = {
    st.DONE: "#1b7f3b", st.FAILED: "#b3261e", st.GENERATING: "#1a5fb4", st.CLEANING: "#1a5fb4",
    st.RAW_READY: "#8a5a00", st.SKIPPED: "#777777", st.PENDING: "#222222",
}


class QueueLogHandler(logging.Handler):
    def __init__(self, q: queue.Queue):
        super().__init__()
        self.q = q

    def emit(self, record):
        try:
            self.q.put(("log", (record.levelno, self.format(record))))
        except Exception:
            pass


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title(f"Flow Video Automator {__version__}")
        self.geometry("1220x820")
        self.minsize(980, 640)
        self.events: queue.Queue = queue.Queue()
        self.cfg = Config.load()
        self.prompts = []
        self.store: st.StateStore | None = None
        self.pipeline: Pipeline | None = None
        self.worker: threading.Thread | None = None
        self._setup_logging()
        self._build()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(150, self._pump)
        if self.cfg.prompts_file and Path(self.cfg.prompts_file).exists():
            self.load(silent=True)

    # ------------------------------------------------------------------ setup
    def _setup_logging(self):
        logs = APP_DIR / "logs"
        logs.mkdir(exist_ok=True)
        log.setLevel(logging.DEBUG)
        fh = RotatingFileHandler(logs / "flow_automator.log", maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
        fh.setLevel(logging.DEBUG)
        gh = QueueLogHandler(self.events)
        gh.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))
        gh.setLevel(logging.INFO)
        log.handlers[:] = [fh, gh]

    def _build(self):
        style = ttk.Style(self)
        if "vista" in style.theme_names():
            style.theme_use("vista")
        style.configure("Treeview", rowheight=24)
        style.configure("Big.TButton", padding=(14, 6))

        pad = {"padx": 6, "pady": 3}
        top = ttk.LabelFrame(self, text="Setup")
        top.pack(fill="x", padx=10, pady=(10, 4))
        top.columnconfigure(1, weight=1)

        self.v_prompts = tk.StringVar(value=self.cfg.prompts_file)
        self.v_out = tk.StringVar(value=self.cfg.output_dir)
        self.v_dl = tk.StringVar(value=self.cfg.downloads_dir)
        self.v_flow = tk.StringVar(value=self.cfg.flow_url)
        rows = [
            ("Prompts file (.md)", self.v_prompts, self._browse_prompts, "Load"),
            ("Output folder", self.v_out, lambda: self._browse_dir(self.v_out), None),
            ("Downloads folder", self.v_dl, lambda: self._browse_dir(self.v_dl), None),
        ]
        for r, (label, var, cmd, extra) in enumerate(rows):
            ttk.Label(top, text=label).grid(row=r, column=0, sticky="w", **pad)
            ttk.Entry(top, textvariable=var).grid(row=r, column=1, sticky="ew", **pad)
            ttk.Button(top, text="Browse...", command=cmd).grid(row=r, column=2, **pad)
            if extra:
                ttk.Button(top, text=extra, command=self.load).grid(row=r, column=3, **pad)
        ttk.Label(top, text="Flow project URL").grid(row=3, column=0, sticky="w", **pad)
        ttk.Entry(top, textvariable=self.v_flow).grid(row=3, column=1, sticky="ew", **pad)
        ttk.Button(top, text="Open Chrome", command=self.open_chrome).grid(row=3, column=2, columnspan=2, sticky="ew", **pad)

        opts = ttk.Frame(top)
        opts.grid(row=4, column=0, columnspan=4, sticky="w", padx=2, pady=(2, 6))
        self.v_remove = tk.BooleanVar(value=self.cfg.remove_watermark)
        self.v_parallel = tk.BooleanVar(value=self.cfg.parallel_cleanup)
        self.v_assist = tk.BooleanVar(value=self.cfg.manual_assist)
        self.v_attempts = tk.IntVar(value=self.cfg.max_attempts)
        ttk.Checkbutton(opts, text="Remove watermark", variable=self.v_remove).pack(side="left", padx=(6, 2))
        self.v_method = tk.StringVar(value=METHOD_LABELS.get(self.cfg.watermark_method, METHOD_LABELS["local"]))
        ttk.Combobox(opts, textvariable=self.v_method, values=list(METHOD_LABELS.values()), state="readonly",
                     width=26).pack(side="left", padx=(0, 6))
        self.v_4k = tk.BooleanVar(value=self.cfg.upscale_4k)
        ttk.Checkbutton(opts, text="Upscale to 4K", variable=self.v_4k).pack(side="left", padx=6)
        ttk.Checkbutton(opts, text="Clean while the next clip generates", variable=self.v_parallel).pack(side="left", padx=6)
        ttk.Checkbutton(opts, text="Ask me to click when a control can't be found", variable=self.v_assist).pack(side="left", padx=6)
        ttk.Label(opts, text="Tries per step:").pack(side="left", padx=(14, 2))
        ttk.Spinbox(opts, from_=1, to=5, width=3, textvariable=self.v_attempts).pack(side="left")
        ttk.Button(opts, text="Advanced settings...", command=self.edit_config).pack(side="left", padx=14)

        # action bar
        bar = ttk.Frame(self)
        bar.pack(fill="x", padx=10, pady=4)
        self.b_start = ttk.Button(bar, text="Start", style="Big.TButton", command=self.start)
        self.b_start.pack(side="left")
        self.b_stop = ttk.Button(bar, text="Stop after current", command=self.stop, state="disabled")
        self.b_stop.pack(side="left", padx=4)
        self.b_abort = ttk.Button(bar, text="Abort now", command=self.abort, state="disabled")
        self.b_abort.pack(side="left", padx=4)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Button(bar, text="Retry failed", command=self.retry_failed).pack(side="left", padx=2)
        ttk.Button(bar, text="Run selected", command=self.run_selected).pack(side="left", padx=2)
        ttk.Button(bar, text="Regenerate selected", command=lambda: self.reset_selected(False)).pack(side="left", padx=2)
        ttk.Button(bar, text="Redo watermark for selected", command=lambda: self.reset_selected(True)).pack(side="left", padx=2)
        ttk.Separator(bar, orient="vertical").pack(side="left", fill="y", padx=8)
        ttk.Button(bar, text="Open output folder", command=self.open_output).pack(side="left", padx=2)
        ttk.Button(bar, text="Page snapshot", command=self.snapshot).pack(side="left", padx=2)

        # manual-assist banner
        self.banner = tk.Frame(self, bg="#fff4ce", highlightbackground="#e0b000", highlightthickness=1)
        self.banner_text = tk.Label(self.banner, bg="#fff4ce", fg="#5a4100", anchor="w", justify="left",
                                    font=("Segoe UI", 10, "bold"), wraplength=980)
        self.banner_text.pack(side="left", fill="x", expand=True, padx=10, pady=8)
        ttk.Button(self.banner, text="Skip this step", command=self.skip_step).pack(side="right", padx=10)

        # table + log
        self.panes = ttk.PanedWindow(self, orient="vertical")
        self.panes.pack(fill="both", expand=True, padx=10, pady=(4, 4))
        tf = ttk.Frame(self.panes)
        cols = ("line", "section", "status", "tries", "info")
        self.tree = ttk.Treeview(tf, columns=cols, show="headings", selectmode="extended")
        for c, text, w, stretch in (("line", "Line", 80, False), ("section", "Section", 170, False),
                                    ("status", "Status", 150, False), ("tries", "Tries", 50, False),
                                    ("info", "Prompt / result", 600, True)):
            self.tree.heading(c, text=text)
            self.tree.column(c, width=w, stretch=stretch, anchor="w")
        for s, color in STATUS_COLORS.items():
            self.tree.tag_configure(s, foreground=color)
        sb = ttk.Scrollbar(tf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", self._show_details)
        self.panes.add(tf, weight=3)

        lf = ttk.Frame(self.panes)
        self.logbox = tk.Text(lf, height=10, wrap="word", font=("Consolas", 9), state="disabled",
                              bg="#fbfbfb", relief="flat")
        for name, color in (("warn", "#8a5a00"), ("err", "#b3261e")):
            self.logbox.tag_configure(name, foreground=color)
        lsb = ttk.Scrollbar(lf, orient="vertical", command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=lsb.set)
        self.logbox.pack(side="left", fill="both", expand=True)
        lsb.pack(side="right", fill="y")
        self.panes.add(lf, weight=1)

        self.v_summary = tk.StringVar(value="Load a prompts file to begin.")
        ttk.Label(self, textvariable=self.v_summary, anchor="w").pack(fill="x", padx=12, pady=(0, 8))

    # ------------------------------------------------------------------ helpers
    def _browse_prompts(self):
        f = filedialog.askopenfilename(title="Prompts file", filetypes=[("Markdown", "*.md"), ("All files", "*.*")],
                                       initialdir=Path(self.v_prompts.get() or APP_DIR).parent)
        if f:
            self.v_prompts.set(f)
            self.load()

    def _browse_dir(self, var):
        d = filedialog.askdirectory(initialdir=var.get() or str(APP_DIR))
        if d:
            var.set(d)

    def _read_fields(self) -> bool:
        c = self.cfg
        c.prompts_file = self.v_prompts.get().strip().strip('"')
        c.output_dir = self.v_out.get().strip().strip('"')
        c.downloads_dir = self.v_dl.get().strip().strip('"')
        c.flow_url = self.v_flow.get().strip() or c.flow_url
        c.remove_watermark = self.v_remove.get()
        c.upscale_4k = self.v_4k.get()
        c.watermark_method = next((k for k, v in METHOD_LABELS.items() if v == self.v_method.get()), "local")
        c.parallel_cleanup = self.v_parallel.get()
        c.manual_assist = self.v_assist.get()
        try:
            c.max_attempts = max(1, int(self.v_attempts.get()))
        except (tk.TclError, ValueError):
            c.max_attempts = 2
        if not c.output_dir and c.prompts_file:
            c.output_dir = str(c.resolved_output_dir())
            self.v_out.set(c.output_dir)
        c.save()
        return True

    def _running(self) -> bool:
        return bool(self.worker and self.worker.is_alive())

    # ------------------------------------------------------------------ loading
    def load(self, silent: bool = False) -> bool:
        self._read_fields()
        path = self.cfg.prompts_file
        if not path or not Path(path).exists():
            if not silent:
                messagebox.showerror("Prompts file", "Choose an existing .md prompts file.")
            return False
        try:
            items, warnings = load_prompts(path, self.cfg.id_prefix, self.cfg.id_pad)
        except Exception as e:
            messagebox.showerror("Prompts file", f"Could not read the file:\n{e}")
            return False
        out = self.cfg.resolved_output_dir()
        out.mkdir(parents=True, exist_ok=True)
        if self.store is None or self.store.path != out / st.STATE_FILENAME:
            self.store = st.StateStore(out / st.STATE_FILENAME, on_change=lambda i: self.events.put(("item", i)))
        self.store.sync(items, out, path)
        self.prompts = items
        for w in warnings:
            log.warning(w)
        videos = sum(1 for p in items if p.kind == "video")
        log.info("Loaded %d lines from %s (%d Flow clips, %d skipped)", len(items), Path(path).name,
                 videos, len(items) - videos)
        self._fill_table()
        return True

    def _row_values(self, p, rec):
        status = rec.get("status", st.PENDING)
        label = STATUS_TEXT.get(status, status)
        if status in (st.GENERATING, st.CLEANING) and rec.get("stage"):
            label = rec["stage"].capitalize()
        if status == st.FAILED:
            info = f"[{rec.get('failed_stage', '?')}] {rec.get('error', '')}"
        elif status == st.DONE:
            info = Path(rec.get("final_path", "")).name
            if rec.get("resolution"):
                info += f"  ({rec['resolution']})"
            if rec.get("prompt_changed"):
                info += "  - prompt edited since generated"
        elif status == st.SKIPPED:
            info = rec.get("note", "")
        else:
            info = (rec.get("note") + " | " if rec.get("note") else "") + p.prompt
        return (p.label, p.section, label, rec.get("attempts", 0) or "", info)

    def _fill_table(self):
        self.tree.delete(*self.tree.get_children())
        recs = self.store.all() if self.store else {}
        for p in self.prompts:
            rec = recs.get(p.id, {})
            self.tree.insert("", "end", iid=p.id, values=self._row_values(p, rec), tags=(rec.get("status", st.PENDING),))
        self._update_summary()

    def _refresh_row(self, item_id):
        p = next((x for x in self.prompts if x.id == item_id), None)
        if not p or not self.tree.exists(item_id) or not self.store:
            return
        rec = self.store.get(item_id)
        self.tree.item(item_id, values=self._row_values(p, rec), tags=(rec.get("status", st.PENDING),))
        if rec.get("status") in (st.GENERATING, st.CLEANING):
            self.tree.see(item_id)
        self._update_summary()

    def _update_summary(self):
        if not self.store:
            return
        counts: dict[str, int] = {}
        recs = self.store.all()
        for p in self.prompts:
            s = recs.get(p.id, {}).get("status", st.PENDING)
            counts[s] = counts.get(s, 0) + 1
        total = sum(1 for p in self.prompts if p.kind == "video")
        parts = [f"Done {counts.get(st.DONE, 0)} / {total}"]
        for s in (st.GENERATING, st.CLEANING, st.RAW_READY, st.PENDING, st.FAILED, st.SKIPPED):
            if counts.get(s):
                parts.append(f"{STATUS_TEXT[s]} {counts[s]}")
        self.v_summary.set("   ·   ".join(parts) + f"      Output: {self.cfg.resolved_output_dir()}")

    def _show_details(self, _event=None):
        sel = self.tree.selection()
        if not sel or not self.store:
            return
        p = next(x for x in self.prompts if x.id == sel[0])
        rec = self.store.get(p.id)
        lines = [f"{p.label}  ->  {p.id}.mp4", f"Section: {p.section}", "", "Narration:", p.narration, "",
                 "Prompt:", p.prompt or p.note, ""]
        for k in ("status", "stage", "attempts", "failed_stage", "error", "raw_path", "final_path",
                  "resolution", "generated_at", "finished_at", "note"):
            if rec.get(k):
                lines.append(f"{k}: {rec[k]}")
        messagebox.showinfo(p.label, "\n".join(lines))

    # ------------------------------------------------------------------ actions
    def open_chrome(self):
        self._read_fields()

        def work():
            try:
                started = ensure_chrome(self.cfg, [self.cfg.flow_url])
                log.info("Chrome is ready%s. Sign in to Google there and open your Flow project "
                         "(Veo, 16:9, 1 output per prompt), then paste the project URL above.",
                         "" if started else " (already running)")
            except Exception as e:
                log.error("Could not start Chrome: %s", e)
        threading.Thread(target=work, daemon=True).start()

    def start(self, only_ids=None):
        if self._running():
            return
        if not self.load(silent=False):
            return
        if not self.cfg.output_dir:
            messagebox.showerror("Output folder", "Choose an output folder.")
            return
        self.pipeline = Pipeline(self.cfg, self.prompts, self.store, self._emit, only_ids)

        def target():
            try:
                asyncio.run(self.pipeline.run())
            except Exception as e:
                log.error("Run stopped with an error: %s", e)
                log.debug(traceback.format_exc())
            finally:
                self.events.put(("finished", None))

        self.worker = threading.Thread(target=target, daemon=True)
        self.worker.start()
        self._set_running(True)

    def _emit(self, kind, payload=None):
        self.events.put((kind, payload))

    def run_selected(self):
        ids = list(self.tree.selection())
        if not ids:
            messagebox.showinfo("Run selected", "Select one or more lines in the table first.")
            return
        if self.store:
            self.store.reset_failed(ids)
        self.start(only_ids=ids)

    def stop(self):
        if self.pipeline:
            self.pipeline.request_stop()
            log.info("Will stop after the current step finishes.")

    def abort(self):
        if self.pipeline and messagebox.askyesno("Abort", "Stop right now? The current line goes back to its last finished stage."):
            self.pipeline.request_abort()

    def skip_step(self):
        if self.pipeline:
            self.pipeline.skip_manual_step()

    def retry_failed(self):
        if not self.store:
            return
        ids = self.store.reset_failed()
        log.info("%d failed line(s) queued for retry.", len(ids))
        if ids and not self._running():
            self.start()

    def reset_selected(self, keep_raw: bool):
        if not self.store or self._running():
            if self._running():
                messagebox.showinfo("Busy", "Stop the run first.")
            return
        ids = list(self.tree.selection())
        if not ids:
            messagebox.showinfo("Reset", "Select one or more lines in the table first.")
            return
        what = "redo watermark removal for" if keep_raw else "generate again (uses Flow credits)"
        if not messagebox.askyesno("Reset", f"{what.capitalize()} {len(ids)} line(s)?\n"
                                   "Existing output files are moved to _replaced when the new one is ready."):
            return
        done = self.store.reset(ids, keep_raw)
        log.info("%d line(s) reset. Press Start or Run selected.", len(done))

    def open_output(self):
        self._read_fields()
        out = self.cfg.resolved_output_dir()
        out.mkdir(parents=True, exist_ok=True)
        os.startfile(out)

    def edit_config(self):
        self._read_fields()
        messagebox.showinfo("Advanced settings",
                            "config.json opens in Notepad. It holds timeouts and the page selectors.\n"
                            "Save it, then restart the app for changes to apply.")
        os.startfile(CONFIG_PATH)

    def snapshot(self):
        self._read_fields()

        def work():
            try:
                saved = asyncio.run(dump_open_pages(self.cfg))
                log.info("Saved %d page snapshot(s): %s", len(saved), "; ".join(saved) or "no Flow/remover tab open")
            except Exception as e:
                log.error("Snapshot failed: %s", e)
        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------------ event pump
    def _set_running(self, running: bool):
        self.b_start.configure(state="disabled" if running else "normal")
        self.b_stop.configure(state="normal" if running else "disabled")
        self.b_abort.configure(state="normal" if running else "disabled")

    def _append_log(self, level, text):
        self.logbox.configure(state="normal")
        tag = "err" if level >= logging.ERROR else "warn" if level >= logging.WARNING else ""
        self.logbox.insert("end", text + "\n", tag)
        if int(self.logbox.index("end-1c").split(".")[0]) > 3000:
            self.logbox.delete("1.0", "500.0")
        self.logbox.see("end")
        self.logbox.configure(state="disabled")

    def _pump(self):
        try:
            for _ in range(300):
                kind, payload = self.events.get_nowait()
                if kind == "log":
                    self._append_log(*payload)
                elif kind == "item":
                    self._refresh_row(payload)
                elif kind == "assist":
                    if payload:
                        self.banner_text.configure(text="Your turn: " + payload)
                        self.banner.pack(fill="x", padx=10, pady=4, before=self.panes)
                        self.bell()
                        self.deiconify()
                    else:
                        self.banner.pack_forget()
                elif kind == "notice":
                    self.deiconify()
                    messagebox.showwarning("Run stopped", payload)
                elif kind == "finished":
                    self._set_running(False)
                    self.banner.pack_forget()
                    self._update_summary()
        except queue.Empty:
            pass
        self.after(150, self._pump)

    def _on_close(self):
        if self._running():
            if not messagebox.askyesno("Quit", "A run is in progress. Abort it and quit?"):
                return
            self.pipeline.request_abort()
            self.worker.join(timeout=8)
        try:
            self._read_fields()
        except Exception:
            pass
        self.destroy()


def main():
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    App().mainloop()


if __name__ == "__main__":
    main()
