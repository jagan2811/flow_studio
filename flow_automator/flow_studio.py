"""Flow Studio: generate a prompts file's clips in Google Flow from one window.

connect the Flow account -> load the .md -> one card per "Line NN" -> Generate ->
each clip is downloaded at 1080p and saved as line_001.mp4, line_002.mp4, ...

The generation itself is the tested Flow pipeline (pipeline.py / flow.py). This module adds
the account check, the window and the bookkeeping the window shows.

Usage: "Flow Studio.exe" [prompts.md] [--no-window]
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import state as st
from .batch_web import Dialogs, close_leftover_windows, maximize_window, open_window, single_instance
from .browser import connect, debug_port_open, ensure_chrome, is_flow_url
from .config import APP_DIR, Config
from .delogo import NO_WINDOW, available_encoders, find_tool, pick_encoder
from .flow import FlowBot
from .pipeline import Pipeline
from .prompts import load_prompts

WEB_DIR = Path(__file__).resolve().parent / "web"
QUALITY = {"high": 16, "very_high": 12, "small": 20}   # same levels as Veo Mark Remover
WINDOW_PROFILE = APP_DIR / "studio_window_profile"
RUNNING_FILE = APP_DIR / "studio_running.json"
log = logging.getLogger("flowauto")              # shared with the Flow pipeline's own messages

ACCOUNT_JS = """([chipSel, titleSel]) => {
  const acc = document.querySelector("[aria-label^='Google Account']");
  const plan = document.querySelector("[aria-label='Account details']");
  const chip = document.querySelector(chipSel);
  const box = document.querySelector("[role='textbox'][contenteditable='true'], textarea");
  const warn = [...document.querySelectorAll("button[aria-label*='Insufficient credits' i]")]
    .find(b => b.getBoundingClientRect().width > 0);           // only a warning that is actually shown
  const flagged = [...document.querySelectorAll('flow-error-tile')].filter(e => /unusual activity/i.test(e.innerText || '')).length;
  const t = document.querySelector(titleSel);
  const project = ((t && t.innerText) || (document.title.split(/\\s[–-]\\s/)[1] || '')).trim();
  return {account: acc ? acc.getAttribute('aria-label') : '', plan: plan ? (plan.innerText || '').trim() : '', project, flagged,
          chip: chip ? (chip.innerText || '').replace(/\\s+/g, ' ').trim() : '', promptBox: !!box, noCredits: !!warn};
}"""


def setup_logging():
    (APP_DIR / "logs").mkdir(parents=True, exist_ok=True)
    if getattr(sys, "frozen", False) and sys.stderr is None:
        try:
            sys.stderr = open(APP_DIR / "logs" / "errors.txt", "a", encoding="utf-8", buffering=1)
        except OSError:
            pass
    h = RotatingFileHandler(APP_DIR / "logs" / "flow_studio.log", maxBytes=5_000_000, backupCount=3, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
    log.handlers[:] = [h]
    log.setLevel(logging.INFO)


class Studio:
    def __init__(self):
        self.cfg = Config.load()
        self.lock = threading.RLock()
        self.prompts = []
        self.warnings: list[str] = []
        self.store: st.StateStore | None = None
        self.pipeline: Pipeline | None = None
        self.running = False
        self.run_ids: list[str] = []
        self.run_started = 0.0
        self.run_ended = 0.0
        self.started: dict[str, float] = {}       # line id -> when generation started (this session)
        self.finished: dict[str, float] = {}
        self.assist_msg = ""
        self.notices: list[dict] = []
        self._nid = 0
        self.conn: dict = {"state": "unknown"}
        self._check_lock = threading.Lock()
        self.deep_pending = False                # a full check (model + credits) the window is waiting for
        self.check_step = ""
        self.thumb_dir = Path(tempfile.mkdtemp(prefix="flow_thumbs_"))
        self.thumbs: dict[str, Path] = {}
        self.model_info: dict = {}               # model and credits per clip, read from Flow's settings popup
        self.balance: dict = {}                  # credits left and reset date, read from Flow's account panel
        self.balance_at = 0.0
        self.encoders: dict | None = None
        self.cfg.delogo_crf = QUALITY.get(self.cfg.quality, 16)
        threading.Thread(target=self._check_encoders, daemon=True).start()
        if self.cfg.prompts_file and Path(self.cfg.prompts_file).exists():
            try:
                self.load(self.cfg.prompts_file)
            except Exception as e:
                log.warning("could not reload %s: %s", self.cfg.prompts_file, e)

    # ------------------------------------------------------------------ messages
    def notice(self, text: str, kind: str = "info"):
        with self.lock:
            self._nid += 1
            self.notices = (self.notices + [{"id": self._nid, "text": text, "kind": kind}])[-6:]

    def _emit(self, kind, payload=None):
        if kind == "assist":
            self.assist_msg = payload or ""
        elif kind == "notice":
            self.notice(str(payload), "warn")

    # ------------------------------------------------------------------ prompts
    def load(self, path: str) -> int:
        if self.running:
            raise RuntimeError("Stop the current run before loading another file.")
        items, warnings = load_prompts(path, self.cfg.id_prefix, self.cfg.id_pad)
        if not items:
            raise RuntimeError("No 'Line NN' prompts found in that file.")
        self.cfg.prompts_file = str(path)
        if not self.cfg.output_dir:
            self.cfg.output_dir = str(self.cfg.resolved_output_dir())
        out = Path(self.cfg.output_dir)
        out.mkdir(parents=True, exist_ok=True)
        store = st.StateStore(out / st.STATE_FILENAME, on_change=self._changed)
        store.sync(items, out, str(path))
        with self.lock:
            self.prompts, self.warnings, self.store = items, warnings, store
        self.cfg.save()
        for w in warnings:
            log.warning(w)
        videos = sum(1 for p in items if p.kind == "video")
        log.info("Loaded %d lines from %s (%d to generate)", len(items), Path(path).name, videos)
        return len(items)

    def clear(self) -> str:
        """Unload the prompts file. Saved clips and their status file in the output folder stay as they are."""
        with self.lock:
            if self.running:
                return "Stop the current run before clearing the list."
            self.prompts, self.warnings, self.store = [], [], None
            self.run_ids, self.run_started, self.run_ended = [], 0.0, 0.0
            self.started.clear()
            self.finished.clear()
            self.thumbs.clear()
        self.cfg.prompts_file = ""
        self.cfg.save()
        log.info("Prompts list cleared")
        return ""

    def set_output(self, folder: str):
        self.cfg.output_dir = folder
        self.cfg.save()
        if self.cfg.prompts_file:
            self.load(self.cfg.prompts_file)

    def _changed(self, item_id: str):
        rec = self.store.get(item_id) if self.store else {}
        s = rec.get("status")
        now = time.time()
        if s == st.GENERATING and item_id not in self.started:
            self.started[item_id] = now
            self.finished.pop(item_id, None)
        elif s in (st.RAW_READY, st.DONE, st.FAILED) and item_id in self.started and item_id not in self.finished:
            self.finished[item_id] = now
        if s == st.DONE:
            threading.Thread(target=self._thumb, args=(item_id,), daemon=True).start()
        if s == st.PENDING:                         # reset / aborted: forget timings
            self.started.pop(item_id, None)
            self.finished.pop(item_id, None)

    def _thumb(self, item_id: str):
        rec = self.store.get(item_id) if self.store else {}
        src = rec.get("final_path")
        if not src or not Path(src).exists():
            return
        try:
            dst = self.thumb_dir / f"{item_id}.jpg"
            subprocess.run([find_tool("ffmpeg", self.cfg.ffmpeg_path), "-v", "error", "-y", "-ss", "2", "-i", src,
                            "-frames:v", "1", "-vf", "scale=240:-2", "-q:v", "4", str(dst)],
                           capture_output=True, creationflags=NO_WINDOW, timeout=30)
            if dst.exists():
                self.thumbs[item_id] = dst
        except Exception:
            pass

    # ------------------------------------------------------------------ Flow account
    def connect(self):
        """Open the app's Chrome on Flow (the user signs in there once), then check the account."""
        self.check_step = "Opening Flow in Chrome"
        try:
            ensure_chrome(self.cfg, [self.cfg.flow_url])
        except Exception as e:
            self.deep_pending, self.check_step = False, ""
            self.notice(f"Could not start Chrome: {e}", "warn")
            return
        time.sleep(2)
        self.check(deep=True)

    def _check_encoders(self):
        try:
            self.encoders = available_encoders(self.cfg)
        except Exception:
            self.encoders = {"nvidia": False, "intel": False, "cpu": True}

    def check(self, deep: bool = False):
        """Read the Flow tab. deep=True also opens Flow's settings popup to read the model and credits.

        A quick background check is skipped while another one runs; a full check waits its turn,
        so pressing the check button is never lost."""
        if self.running:
            self.deep_pending = False
            return
        if deep:
            self.deep_pending = True
            self._check_lock.acquire()
        elif not self._check_lock.acquire(blocking=False):
            return
        try:
            self.check_step = "Looking for the Flow window"
            self.conn = asyncio.run(self._check(deep))
        except Exception as e:
            self.conn = {"state": "error", "detail": str(e)[:200]}
        finally:
            self.check_step = ""
            if deep:
                self.deep_pending = False
            self._check_lock.release()

    async def _check(self, deep: bool = False) -> dict:
        if not debug_port_open(self.cfg.debug_port):
            return {"state": "closed"}
        from playwright.async_api import async_playwright
        async with async_playwright() as pw:
            _, ctx = await connect(pw, self.cfg)
            pages = [p for p in ctx.pages if is_flow_url(p.url, self.cfg) or "accounts.google.com" in p.url]
            if not pages:
                return {"state": "no_flow_tab"}
            page = next((p for p in pages if "/project/" in p.url), pages[0])
            url = page.url
            if "accounts.google.com" in url:
                return {"state": "signing_in"}
            self.check_step = "Reading your account"
            sel = (self.cfg.flow_selectors.get("settings_trigger") or ["button[aria-label='Settings trigger']"])[0]
            title = self.cfg.flow_selectors.get("project_title", ".header-title")
            info = await page.evaluate(ACCOUNT_JS, [sel, title])
            if deep and info.get("account"):
                bot = FlowBot(page, self.cfg, None, None)
                if "/project/" in url:
                    self.check_step = "Reading the model"
                    try:
                        self.model_info = await bot.read_model()
                    except Exception as e:
                        log.debug("model read failed: %s", e)
                self.check_step = "Reading credits left"
                try:
                    bal = await bot.read_balance()
                    if bal:
                        self.balance, self.balance_at = bal, time.time()
                except Exception as e:
                    log.debug("balance read failed: %s", e)
        account = info.get("account", "")
        if not account:
            return {"state": "signed_out", "url": url}
        name = account.split(":", 1)[-1].split("(")[0].strip()
        email = account.split("(")[1].split(")")[0].strip() if "(" in account else ""
        import re
        chip = info.get("chip", "")
        ok = bool(re.search(self.cfg.flow_selectors.get("settings_ok_regex", "."), chip, re.I)) and \
            not re.search(self.cfg.flow_selectors.get("settings_bad_regex", "(?!)"), chip, re.I)
        return {"state": "connected", "model": self.model_info.get("model", ""),
                "credits": self.model_info.get("credits"), "name": name, "email": email, "plan": info.get("plan", ""),
                "project": info.get("project", "") if "/project/" in url else "",
                "flagged": info.get("flagged", 0),
                "balance": self.balance.get("balance"), "resets": self.balance.get("resets", ""),
                "ai_balance": self.balance.get("ai_balance"), "balance_at": self.balance_at,
                "in_project": "/project/" in url, "project_url": url.split("?")[0] if "/project/" in url else "",
                "chip": chip, "chip_ok": ok if chip else None, "no_credits": info.get("noCredits", False)}

    def use_open_project(self):
        self.check(deep=True)
        url = self.conn.get("project_url")
        if url:
            self.cfg.flow_url = url
            self.cfg.save()
            self.notice("Using the project that is open in Flow.", "done")
        else:
            self.notice("Open your project in the Flow window first, then try again.", "warn")

    # ------------------------------------------------------------------ run
    def start(self, ids: list[str] | None = None, retry: bool = False) -> str:
        with self.lock:
            if self.running:
                return "Already running."
            if not self.store:
                return "Load a prompts file first."
            if retry:
                self.store.reset_failed(ids)
            recs = self.store.all()
            pick = [p.id for p in self.prompts if p.kind == "video" and (not ids or p.id in ids)
                    and recs.get(p.id, {}).get("status") in (st.PENDING, st.RAW_READY)]
            if not pick:
                return "Nothing to generate: those lines are done or skipped (use Retry for failed ones)."
            self.run_ids = pick
            self.run_started, self.run_ended = time.time(), 0.0
            self.running = True
            self.assist_msg = ""
            self.pipeline = Pipeline(self.cfg, self.prompts, self.store, self._emit, only_ids=pick)
        log.info("Generate: %d line(s)", len(pick))
        threading.Thread(target=self._run, daemon=True).start()
        return ""

    def _run(self):
        try:
            asyncio.run(self.pipeline.run())
        except Exception as e:
            log.exception("run failed")
            self.notice(f"Run stopped: {e}", "warn")
        finally:
            with self.lock:
                self.running = False
                self.run_ended = time.time()
                self.assist_msg = ""
            recs = self.store.all()
            done = sum(1 for i in self.run_ids if recs.get(i, {}).get("status") == st.DONE)
            failed = sum(1 for i in self.run_ids if recs.get(i, {}).get("status") == st.FAILED)
            self.notice(f"Finished: {done} saved, {failed} failed, {len(self.run_ids) - done - failed} not done.", "done")
            threading.Thread(target=self.check, kwargs={"deep": True}, daemon=True).start()   # fresh balance

    def stop(self):
        if self.pipeline and self.running:
            self.pipeline.request_stop()
            self.notice("Stopping after the current clip.", "info")

    def abort(self):
        if self.pipeline and self.running:
            self.pipeline.request_abort()

    def skip_step(self):
        if self.pipeline:
            self.pipeline.skip_manual_step()

    def reset(self, ids, keep_raw: bool = False):
        if self.running or not self.store:
            return
        self.store.reset(ids, keep_raw)

    # ------------------------------------------------------------------ snapshot for the window
    def _timing(self, now: float, recs: dict) -> dict:
        if not self.run_started:
            return {"elapsed": None, "remaining": None, "finish_at": ""}
        end = now if self.running else (self.run_ended or now)
        elapsed = end - self.run_started
        if not self.running:
            return {"elapsed": round(elapsed), "remaining": 0,
                    "finish_at": time.strftime("%H:%M", time.localtime(self.run_ended)) if self.run_ended else ""}
        took = [self.finished[i] - self.started[i] for i in self.run_ids if i in self.finished and i in self.started]
        if not took:
            return {"elapsed": round(elapsed), "remaining": None, "finish_at": ""}
        per = sum(took) / len(took)
        left = 0.0
        for i in self.run_ids:
            s = recs.get(i, {}).get("status")
            if s == st.PENDING:
                left += per
            elif s == st.GENERATING:
                left += max(per * 0.1, per - (now - self.started.get(i, now)))
        return {"elapsed": round(elapsed), "remaining": round(left),
                "finish_at": time.strftime("%H:%M", time.localtime(now + left))}

    def snapshot(self) -> dict:
        now = time.time()
        with self.lock:
            recs = self.store.all() if self.store else {}
            items = []
            for p in self.prompts:
                r = recs.get(p.id, {})
                status = r.get("status", st.PENDING)
                t0 = self.started.get(p.id)
                t1 = self.finished.get(p.id)
                items.append({
                    "id": p.id, "label": p.label, "num": p.number, "section": p.section, "kind": p.kind,
                    "prompt": p.prompt, "narration": p.narration, "note": r.get("note", "") or p.note,
                    "status": status, "stage": r.get("stage", ""), "attempts": r.get("attempts", 0),
                    "error": r.get("error", ""), "failed_stage": r.get("failed_stage", ""),
                    "file": Path(r["final_path"]).name if r.get("final_path") and status == st.DONE else "",
                    "path": r.get("final_path", "") if status == st.DONE else "",
                    "resolution": r.get("resolution", ""), "changed": bool(r.get("prompt_changed")),
                    "thumb": p.id in self.thumbs,
                    "elapsed": round((t1 or now) - t0) if t0 and status in (st.GENERATING, st.RAW_READY, st.CLEANING) or (t0 and t1) else None,
                })
            counts: dict[str, int] = {}
            for it in items:
                counts[it["status"]] = counts.get(it["status"], 0) + 1
            run_total = len(self.run_ids)
            run_done = sum(1 for i in self.run_ids if recs.get(i, {}).get("status") in (st.DONE, st.FAILED))
            partial = 0.0
            for i in self.run_ids:
                s = recs.get(i, {})
                if s.get("status") == st.GENERATING:
                    partial += 0.5 if s.get("stage") == "upscaling" else 0.15
                elif s.get("status") in (st.RAW_READY, st.CLEANING):
                    partial += 0.9
            pct = min(1.0, (run_done + partial) / run_total) if run_total else 0.0
            if run_total and not self.running:
                pct = run_done / run_total
            return {
                "file": self.cfg.prompts_file, "file_name": Path(self.cfg.prompts_file).name if self.cfg.prompts_file else "",
                "output_dir": self.cfg.output_dir, "flow_url": self.cfg.flow_url, "warnings": self.warnings,
                "items": items, "counts": counts, "running": self.running, "percent": round(pct, 4),
                "run_total": run_total, "run_done": run_done, "timing": self._timing(now, recs),
                "assist": self.assist_msg, "notices": list(self.notices), "conn": self.conn,
                "checking": self.deep_pending, "check_step": self.check_step if self.deep_pending else "",
                "settings": {"remove_watermark": self.cfg.remove_watermark, "max_attempts": self.cfg.max_attempts,
                             "upscale_4k": self.cfg.upscale_4k, "encoder": self.cfg.encoder,
                             "quality": self.cfg.quality, "flow_parallel": self.cfg.flow_parallel},
            "encoders": self.encoders,
            "encoder_active": pick_encoder(self.cfg.encoder, self.cfg) if self.encoders else "",
            }

    def shutdown(self):
        self.abort()
        shutil.rmtree(self.thumb_dir, ignore_errors=True)


# ---------------------------------------------------------------------- window app
class App:
    def __init__(self, studio: Studio):
        self.s = studio
        self.dialogs = Dialogs()
        self.token = secrets.token_hex(16)
        self.last_seen = time.time()
        self.bye_at = 0.0

    def api(self, name: str, body: dict):
        s = self.s
        if name == "state":
            return s.snapshot()
        if name == "bye":
            self.bye_at = time.time()
            return {}
        if name == "load":
            f = self.dialogs.ask("askopenfilename", title="Prompts file (.md)",
                                 initialdir=str(Path(s.cfg.prompts_file).parent) if s.cfg.prompts_file else str(Path.home()),
                                 filetypes=[("Markdown", "*.md"), ("All files", "*.*")])
            if f:
                try:
                    n = s.load(f)
                    s.notice(f"Loaded {n} lines from {Path(f).name}.", "done")
                except Exception as e:
                    s.notice(str(e), "warn")
            return {}
        if name == "clear":
            err = s.clear()
            s.notice(err or "List cleared. Saved clips are still in the output folder.", "warn" if err else "done")
            return {"error": err}
        if name == "reload":
            if s.cfg.prompts_file:
                try:
                    s.load(s.cfg.prompts_file)
                    s.notice("Prompts reloaded.", "done")
                except Exception as e:
                    s.notice(str(e), "warn")
            return {}
        if name == "output":
            d = self.dialogs.ask("askdirectory", title="Save clips to", initialdir=s.cfg.output_dir or str(Path.home()))
            if d:
                s.set_output(d)
            return {}
        if name in ("connect", "check", "use_project") and not s.running:
            s.deep_pending = True                # the window shows the loader straight away
        if name == "connect":
            threading.Thread(target=s.connect, daemon=True).start()
            return {}
        if name == "check":
            threading.Thread(target=s.check, kwargs={"deep": True}, daemon=True).start()
            return {}
        if name == "use_project":
            threading.Thread(target=s.use_open_project, daemon=True).start()
            return {}
        if name == "setting":
            k, v = body.get("key"), body.get("value")
            if k in ("remove_watermark", "upscale_4k"):
                setattr(s.cfg, k, bool(v))
            elif k == "max_attempts":
                s.cfg.max_attempts = max(1, min(5, int(v)))
            elif k == "flow_parallel":
                s.cfg.flow_parallel = max(1, min(4, int(v)))
            elif k == "encoder" and v in ("auto", "nvidia", "intel", "cpu"):
                s.cfg.encoder = v
            elif k == "quality" and v in QUALITY:
                s.cfg.quality = v
                s.cfg.delogo_crf = QUALITY[v]
            s.cfg.save()
            return {}
        if name in ("generate", "retry"):
            err = s.start(body.get("ids") or None, retry=(name == "retry"))
            if err:
                s.notice(err, "warn")
            return {"error": err}
        if name == "stop":
            s.stop()
            return {}
        if name == "abort":
            s.abort()
            return {}
        if name == "skip":
            s.skip_step()
            return {}
        if name == "regenerate":
            s.reset(body.get("ids", []), keep_raw=False)
            return {}
        if name == "open":
            target = None
            if body.get("id"):
                rec = s.store.get(body["id"]) if s.store else {}
                target = rec.get("final_path")
            elif body.get("what") == "flow":
                threading.Thread(target=lambda: ensure_chrome(s.cfg, [s.cfg.flow_url]), daemon=True).start()
                return {}
            else:
                target = s.cfg.output_dir
            if target and Path(target).exists():
                os.startfile(target)
            return {}
        raise KeyError(name)


def make_handler(app: App):
    html = (WEB_DIR / "flow.html").read_text(encoding="utf-8")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype: str, cache: bool = False):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "private, max-age=3600" if cache else "no-store")
            try:
                self.end_headers()
                self.wfile.write(body)
            except (ConnectionError, OSError):
                pass

        def _authed(self, qs) -> bool:
            tok = self.headers.get("X-Token") or (qs.get("t") or [""])[0]
            return secrets.compare_digest(tok, app.token)

        def do_GET(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            if not self._authed(qs):
                return self._send(403, b"forbidden", "text/plain")
            app.last_seen = time.time()
            if u.path == "/":
                return self._send(200, html.replace("__TOKEN__", app.token).encode("utf-8"), "text/html; charset=utf-8")
            if u.path.startswith("/thumb/"):
                p = app.s.thumbs.get(u.path.rsplit("/", 1)[-1])
                if not p or not p.exists():
                    return self._send(404, b"", "text/plain")
                return self._send(200, p.read_bytes(), "image/jpeg", cache=True)
            return self._send(404, b"not found", "text/plain")

        def do_POST(self):
            u = urlparse(self.path)
            if not self._authed(parse_qs(u.query)) or not u.path.startswith("/api/"):
                return self._send(403, b"forbidden", "text/plain")
            app.last_seen = time.time()
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = json.loads(self.rfile.read(n) or b"{}")
                res = app.api(u.path[5:], body)
                return self._send(200, json.dumps(res).encode(), "application/json")
            except KeyError:
                return self._send(404, b"{}", "application/json")
            except Exception as e:
                log.exception("api %s failed", u.path)
                return self._send(500, json.dumps({"error": str(e)}).encode(), "application/json")

    return Handler


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    headless = "--no-window" in args
    files = [a for a in args if not a.startswith("--") and a.lower().endswith(".md")]
    setup_logging()
    if not headless:
        mutex = single_instance("FlowStudio")
        if mutex is None:
            try:
                info = json.loads(RUNNING_FILE.read_text(encoding="utf-8"))
                open_window(info["url"], WINDOW_PROFILE)
                return
            except Exception:
                pass
        close_leftover_windows(WINDOW_PROFILE)
    studio = Studio()
    if files:
        try:
            studio.load(files[0])
        except Exception as e:
            studio.notice(str(e), "warn")
    app = App(studio)

    class QuietServer(ThreadingHTTPServer):
        daemon_threads = True

        def handle_error(self, request, client_address):
            log.debug("request from %s failed", client_address, exc_info=True)

    server = QuietServer(("127.0.0.1", 0), make_handler(app))
    url = f"http://127.0.0.1:{server.server_address[1]}/?t={app.token}"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=studio.check, daemon=True).start()
    win = None
    if headless:
        print(url, flush=True)
    else:
        try:
            RUNNING_FILE.write_text(json.dumps({"pid": os.getpid(), "url": url}), encoding="utf-8")
        except OSError:
            pass
        win = open_window(url, WINDOW_PROFILE)
        maximize_window("Flow Studio")
    launched = time.time()
    log.info("Flow Studio window at %s", url.split("?")[0])
    last_check = time.time()
    try:
        while True:
            time.sleep(0.3)
            if win is not None and win.poll() is not None:
                if time.time() - launched < 8:
                    win = None                       # browser handed the window to an existing instance
                else:
                    break
            if win is None and not headless and not studio.running:
                quiet = time.time() - app.last_seen
                if (app.bye_at and quiet > 3) or quiet > 90:
                    break
            if not studio.running and time.time() - last_check > 15:
                last_check = time.time()             # keep the account card fresh while idle
                threading.Thread(target=studio.check, daemon=True).start()
    except KeyboardInterrupt:
        pass
    finally:
        studio.shutdown()
        server.shutdown()
        if win is not None and win.poll() is None:
            win.terminate()
        if not headless:
            try:
                RUNNING_FILE.unlink(missing_ok=True)
            except OSError:
                pass


if __name__ == "__main__":
    main()
