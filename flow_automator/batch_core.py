"""Veo Mark Remover engine: the video list, checks, output naming and the processing pool.

UI-independent; batch_web.py puts a window on top of it.
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import APP_DIR, Config
from .delogo import (ENCODER_NAMES, NO_WINDOW, Cancelled, available_encoders, detect_marks, find_tool,
                     marks_label, pick_encoder, probe, remove_mark,
                     upscale_size)

MAX_FILES = 100
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}
QUALITY = {"high": 16, "very_high": 12, "small": 20}
UPSCALE_COST = {"cpu": 5.0, "gpu": 2.5}   # 4K upscale vs mark removal alone (measured, x264 / Quick Sync)
SETTINGS_PATH = APP_DIR / "batch_settings.json"
DEFAULT_SETTINGS = {"output_dir": "", "same_folder": False, "skip_no_mark": True, "overwrite": False,
                    "workers": 2, "quality": "high", "upscale_4k": False, "encoder": "auto",
                    "last_dir": str(Path.home() / "Downloads")}

log = logging.getLogger("veobatch")


def setup_logging():
    (APP_DIR / "logs").mkdir(parents=True, exist_ok=True)
    if getattr(sys, "frozen", False) and sys.stderr is None:
        # a windowed exe has no console: keep Python's error output (crashes, logging errors) in a file
        try:
            sys.stderr = open(APP_DIR / "logs" / "errors.txt", "a", encoding="utf-8", buffering=1)
        except OSError:
            pass
    h = RotatingFileHandler(APP_DIR / "logs" / "veo_mark_remover.log", maxBytes=2_000_000,
                            backupCount=3, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(message)s"))
    log.handlers[:] = [h]
    log.setLevel(logging.INFO)


def fmt_len(sec: float) -> str:
    sec = int(round(sec or 0))
    return f"{sec // 60}:{sec % 60:02d}"


@dataclass
class Item:
    id: str
    path: Path
    info: dict | None = None
    marks: list | None = None           # e.g. ["veo"], ["sparkle"], []; None = not checked yet
    state: str = "new"                  # new|ready|queued|running|done|skipped|failed|stopped
    status: str = "Checking"
    progress: float = 0.0
    out: Path | None = None
    error: str = ""
    thumb: Path | None = None
    seconds: float = 0.0
    finished_at: float = 0.0
    upscaled: bool = False
    started_at: float = 0.0
    weight: float = 0.0                 # expected work this run: seconds of video, x5 when upscaling
    encoder: str = ""                   # encoder actually used ("nvidia", "intel", "cpu")
    mark_t: float = 0.0                 # time and progress when the encode passed 10 % (after start-up)
    mark_p: float = 0.0


class Engine:
    def __init__(self, settings_path: Path | None = None):
        self.cfg = Config.load()
        self.settings_path = Path(settings_path or SETTINGS_PATH)   # read at call time (tests can redirect it)
        self.settings = dict(DEFAULT_SETTINGS)
        try:
            self.settings.update(json.loads(self.settings_path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
        self.lock = threading.RLock()
        self.items: dict[str, Item] = {}
        self._next = 0
        self.cancel = threading.Event()
        self.running = False
        self.run_total = 0
        self.run_started = 0.0
        self.run_ended = 0.0
        self.run_jobs: list[str] = []
        self.run_summary = ""
        self.notices: list[dict] = []
        self._notice_id = 0
        self.probe_pool = ThreadPoolExecutor(max_workers=max(4, min(8, (os.cpu_count() or 4))))
        self.encoders: dict | None = None          # which encoders work here (checked in the background)
        threading.Thread(target=self._check_encoders, daemon=True).start()
        self.thumb_dir = Path(tempfile.mkdtemp(prefix="veo_thumbs_"))

    # ------------------------------------------------------------------ notices
    def notice(self, text: str, kind: str = "info"):
        with self.lock:
            self._notice_id += 1
            self.notices = (self.notices + [{"id": self._notice_id, "text": text, "kind": kind}])[-5:]

    def ffmpeg_problem(self) -> str:
        try:
            find_tool("ffmpeg", self.cfg.ffmpeg_path)
            find_tool("ffprobe", self.cfg.ffmpeg_path)
            return ""
        except Exception as e:
            return f"{e} Install it with: winget install Gyan.FFmpeg"

    # ------------------------------------------------------------------ settings
    def update_settings(self, changes: dict):
        with self.lock:
            for k, v in changes.items():
                if k in DEFAULT_SETTINGS:
                    self.settings[k] = v
            self.settings["workers"] = max(1, min(4, int(self.settings.get("workers") or 2)))
            if self.settings.get("quality") not in QUALITY:
                self.settings["quality"] = "high"
        self.save_settings()

    def save_settings(self):
        try:
            self.settings_path.parent.mkdir(parents=True, exist_ok=True)
            self.settings_path.write_text(json.dumps(self.settings, indent=2), encoding="utf-8")
        except OSError:
            pass

    # ------------------------------------------------------------------ list
    def add_paths(self, paths) -> int:
        if self.running:
            self.notice("Wait for the current batch to finish, or press Stop.", "warn")
            return 0
        expanded = []
        for p in map(Path, paths):
            if p.is_dir():
                expanded += sorted(q for q in p.iterdir() if q.is_file() and q.suffix.lower() in VIDEO_EXTS)
            else:
                expanded.append(p)
        with self.lock:
            have = {str(i.path.resolve()).lower() for i in self.items.values()}
            new = []
            for p in expanded:
                key = str(p.resolve()).lower()
                if key in have or p.suffix.lower() not in VIDEO_EXTS or p.name.endswith(".part.mp4"):
                    continue
                have.add(key)
                new.append(p)
            room = MAX_FILES - len(self.items)
            if len(new) > room:
                self.notice(f"The list holds at most {MAX_FILES} videos. Added the first {max(room, 0)} "
                            f"of {len(new)}.", "warn")
                new = new[:max(room, 0)]
            for p in new:
                iid = str(self._next)
                self._next += 1
                self.items[iid] = Item(iid, p)
                self.probe_pool.submit(self._probe_one, iid)
            if new:
                self.settings["last_dir"] = str(new[0].parent)
                if not self.settings.get("output_dir") and not self.settings.get("same_folder"):
                    self.settings["output_dir"] = str(new[0].parent / "no_watermark")
        if new:
            self.save_settings()
        return len(new)

    def _probe_one(self, iid):
        it = self.items.get(iid)
        if not it:
            return
        try:
            info = probe(it.path, cfg=self.cfg)
            it.info = info                          # size and length show straight away
            it.status = "Checking for marks"
            it.thumb = self._make_thumb(it.path, info)
            it.marks = detect_marks(it.path, self.cfg, info)
            it.state, it.status = "ready", "Ready"
        except Exception as e:
            it.state, it.status, it.error = "failed", "Can't read this file", str(e)

    def _make_thumb(self, path: Path, info: dict) -> Path | None:
        try:
            ffmpeg = find_tool("ffmpeg", self.cfg.ffmpeg_path)
            t = min(1.0, (info.get("duration") or 2) / 2)
            dst = self.thumb_dir / f"{abs(hash(str(path)))}.jpg"
            subprocess.run([ffmpeg, "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(path), "-frames:v", "1",
                            "-vf", "scale=240:-2", "-q:v", "4", str(dst)],
                           capture_output=True, creationflags=NO_WINDOW, timeout=30)
            return dst if dst.exists() else None
        except Exception:
            return None

    def remove(self, ids):
        if self.running:
            return
        with self.lock:
            for i in ids:
                self.items.pop(str(i), None)

    def clear(self):
        if self.running:
            return
        with self.lock:
            self.items.clear()

    # ------------------------------------------------------------------ run
    def _plan_outputs(self) -> str:
        same = bool(self.settings.get("same_folder"))
        out_dir = Path(str(self.settings.get("output_dir") or "").strip().strip('"')) if not same else None
        if not same:
            if not str(out_dir) or str(out_dir) == ".":
                return "Choose a folder to save to."
            try:
                out_dir.mkdir(parents=True, exist_ok=True)
            except OSError as e:
                return f"Can't use that output folder: {e}"
        taken: set[str] = set()
        for it in self.items.values():
            folder = it.path.parent if same else out_dir
            stem = it.path.stem + ("_clean" if same or folder.resolve() == it.path.parent.resolve() else "")
            dst = folder / f"{stem}.mp4"
            k = 2
            while str(dst).lower() in taken:
                dst = folder / f"{stem} ({k}).mp4"
                k += 1
            taken.add(str(dst).lower())
            it.out = dst
        return ""

    def start(self, only_failed: bool = False) -> str:
        with self.lock:
            if self.running:
                return "Already running."
            if not self.items:
                return "Add some videos first."
            if any(i.state == "new" for i in self.items.values()):
                return "Some videos are still being checked. Try again in a moment."
            problem = self.ffmpeg_problem()
            if problem:
                return problem
            err = self._plan_outputs()
            if err:
                return err
            jobs = []
            for it in self.items.values():
                if it.info is None:
                    continue
                if only_failed and it.state not in ("failed", "stopped"):
                    continue
                if not only_failed and it.state == "done":
                    continue
                it.state, it.status, it.progress, it.error = "queued", "Waiting", 0.0, ""
                it.started_at, it.finished_at = 0.0, 0.0
                it.weight = self._expected_work(it)
                jobs.append(it.id)
            if not jobs:
                return "Nothing to do: every video is already done." if not only_failed else "No failed videos to retry."
            self.cancel.clear()
            self.running = True
            self.run_total = len(jobs)
            self.run_jobs = list(jobs)
            self.run_started = time.time()
            self.run_ended = 0.0
            self.run_summary = ""
            s = dict(self.settings)
        self.save_settings()
        log.info("Start: %d videos, %d at once, quality %s", len(jobs), s["workers"], s["quality"])
        threading.Thread(target=self._run, args=(jobs, s), daemon=True).start()
        return ""

    def _check_encoders(self):
        try:
            self.encoders = available_encoders(self.cfg)
        except Exception as e:
            log.warning("encoder check failed: %s", e)
            self.encoders = {"nvidia": False, "intel": False, "cpu": True}
        log.info("encoders available: %s", ", ".join(k for k, v in self.encoders.items() if v) or "none")

    def active_encoder(self) -> str:
        """The encoder a run would use now, from the setting and what works on this PC."""
        if not self.encoders:
            return "cpu"
        return pick_encoder(self.settings.get("encoder") or "auto", self.cfg)

    def _will_upscale(self, it: Item) -> bool:
        return bool(self.settings.get("upscale_4k")) and it.info is not None and \
            upscale_size(int(it.info["width"]), int(it.info["height"])) is not None

    def _expected_work(self, it: Item) -> float:
        """Seconds of video this item will put through ffmpeg (0 if it will be skipped)."""
        upscale = self._will_upscale(it)
        if self.settings.get("skip_no_mark") and it.marks == [] and not upscale:
            return 0.0
        if it.out is not None and it.out.exists() and not self.settings.get("overwrite"):
            return 0.0
        dur = float((it.info or {}).get("duration") or 1.0)
        cost = UPSCALE_COST["cpu" if self.active_encoder() == "cpu" else "gpu"]
        return dur * (cost if upscale else 1.0)

    def _timing(self, now: float) -> dict:
        """Elapsed time, estimated time left and finish time for the current (or last) run."""
        if not self.run_started:
            return {"elapsed": None, "remaining": None, "finish_at": ""}
        end = now if self.running else (self.run_ended or now)
        elapsed = max(0.0, end - self.run_started)
        jobs = [self.items[i] for i in getattr(self, "run_jobs", []) if i in self.items]
        processed = remaining = 0.0
        longest_left = 0.0
        for it in jobs:
            if it.state == "done":
                processed += it.weight
            elif it.state == "running":
                processed += it.weight * it.progress
                remaining += it.weight * (1 - it.progress)
                left = self._item_left(it, now)
                if left is not None:
                    longest_left = max(longest_left, left)
            elif it.state == "queued":
                remaining += it.weight
        est = None
        if not self.running and self.run_ended:
            return {"elapsed": round(elapsed), "remaining": 0,
                    "finish_at": time.strftime("%H:%M", time.localtime(self.run_ended))}
        total = processed + remaining
        if self.running and total > 0:
            if remaining == 0:
                est = longest_left
            elif processed / total >= 0.05 and elapsed > 3:      # enough measured to be meaningful
                est = max(remaining / (processed / elapsed), longest_left)
        return {"elapsed": round(elapsed), "remaining": None if est is None else round(est),
                "finish_at": time.strftime("%H:%M", time.localtime(now + est)) if est is not None else ""}

    @staticmethod
    def _item_left(it: Item, now: float) -> float | None:
        # speed is measured from 10 % on: the first part of each encode is start-up time
        if it.state != "running" or not it.mark_t or it.progress < 0.2:
            return None
        done = it.progress - it.mark_p
        spent = now - it.mark_t
        if done <= 0 or spent <= 0.5:
            return None
        return spent * (1 - it.progress) / done

    def _run(self, jobs, s):
        cfg = Config.load()
        cfg.delogo_crf = QUALITY.get(s["quality"], 16)
        cfg.upscale_4k = bool(s.get("upscale_4k"))
        cfg.encoder = s.get("encoder") or "auto"
        with ThreadPoolExecutor(max_workers=s["workers"]) as pool:
            for iid in jobs:
                pool.submit(self._process_one, iid, cfg, s["skip_no_mark"], s["overwrite"])
        with self.lock:
            states = [self.items[i].state for i in jobs if i in self.items]
            self.run_ended = time.time()
            self.run_summary = (f"{states.count('done')} done, {states.count('skipped')} skipped, "
                                f"{states.count('failed')} failed, {states.count('stopped')} stopped "
                                f"in {fmt_len(self.run_ended - self.run_started)}")
            self.running = False
        log.info("Finished: %s", self.run_summary)
        self.notice(f"Batch finished: {self.run_summary}.", "done")

    def _process_one(self, iid, cfg, skip_nomark, overwrite):
        it = self.items.get(iid)
        if not it:
            return
        if self.cancel.is_set():
            it.state, it.status, it.finished_at = "stopped", "Stopped", time.time()
            return
        try:
            upscale = cfg.upscale_4k and upscale_size(int(it.info["width"]), int(it.info["height"])) is not None
            if skip_nomark and it.marks == [] and not upscale:
                it.state, it.status, it.weight = "skipped", "No mark found", 0.0
            elif it.out.exists() and not overwrite:
                it.state, it.status, it.weight = "skipped", "Already exists", 0.0
            else:
                it.state, it.status, it.progress = "running", "Processing", 0.0
                t0 = it.started_at = time.time()

                it.mark_t = it.mark_p = 0.0
                report: dict = {}

                def progress(f):
                    if not it.mark_t and f >= 0.1:
                        it.mark_t, it.mark_p = time.time(), f
                    it.progress = f
                # marks == [] with upscale on: nothing to remove, only scaled up
                remove_mark(it.path, it.out, cfg, info=it.info, marks=list(it.marks or []),
                            on_progress=progress, cancel=self.cancel, upscale=upscale, report=report)
                it.upscaled = upscale
                it.encoder = report.get("encoder", "")
                if report.get("fallback"):
                    self.notice(f"{it.path.name}: {report['fallback']}, encoded on the CPU instead.", "warn")
                it.seconds = time.time() - t0
                it.state, it.status = "done", "Done"
                log.info("done: %s -> %s", it.path, it.out)
        except Cancelled:
            it.state, it.status = "stopped", "Stopped"
        except Exception as e:
            it.state, it.status, it.error = "failed", "Failed", str(e)
            log.error("failed: %s: %s", it.path, e)
        it.finished_at = time.time()

    def stop(self):
        if self.running:
            self.cancel.set()

    def wait(self):
        while self.running:
            time.sleep(0.2)

    def output_folder(self) -> Path | None:
        if self.settings.get("same_folder"):
            first = next(iter(self.items.values()), None)
            return first.path.parent if first else None
        d = str(self.settings.get("output_dir") or "").strip()
        return Path(d) if d else None

    # ------------------------------------------------------------------ snapshot for the UI
    def snapshot(self) -> dict:
        with self.lock:
            now = time.time()
            items = list(self.items.values())
            out = []
            for i in items:
                out.append({
                    "id": i.id, "name": i.path.name, "folder": str(i.path.parent),
                    "res": f"{i.info['width']}x{i.info['height']}" if i.info else "",
                    "up4k": bool(i.info and upscale_size(int(i.info["width"]), int(i.info["height"]))),
                    "upscaled": i.upscaled, "encoder": ENCODER_NAMES.get(i.encoder, "") if i.encoder else "",
                    "length": fmt_len(i.info.get("duration")) if i.info else "",
                    "mark": (bool(i.marks) if i.marks is not None else None), "marks": marks_label(i.marks),
                    "state": i.state, "status": i.status,
                    "progress": round(i.progress, 3), "error": i.error,
                    "left": (lambda v: None if v is None else round(v))(self._item_left(i, now)),
                    "out": str(i.out) if i.out and i.state == "done" else "",
                    "out_name": i.out.name if i.out and i.state == "done" else "",
                    "thumb": bool(i.thumb), "seconds": round(i.seconds),
                    "finished": time.strftime("%H:%M:%S", time.localtime(i.finished_at)) if i.finished_at else "",
                })
            counts = {k: sum(1 for i in items if i.state == k)
                      for k in ("new", "ready", "queued", "running", "done", "skipped", "failed", "stopped")}
            if self.running or self.run_total:
                jobs = [self.items[j] for j in self.run_jobs if j in self.items]
                ended = ("done", "skipped", "failed", "stopped")
                finished = sum(1 for i in jobs if i.state in ended)
                total_w = sum(i.weight for i in jobs)
                if total_w > 0:                     # by amount of video, so long clips count more
                    done_w = sum(i.weight if i.state in ended else i.weight * i.progress if i.state == "running" else 0
                                 for i in jobs)
                    pct = min(1.0, done_w / total_w)
                else:
                    partial = sum(i.progress for i in jobs if i.state == "running")
                    pct = min(1.0, (finished + partial) / max(len(jobs), 1))
                if not self.running and jobs and all(i.state in ended for i in jobs):
                    pct = 1.0
            else:
                finished, pct = 0, 0.0
            return {
                "items": out, "counts": counts, "total": len(items), "max": MAX_FILES,
                "running": self.running, "run_total": self.run_total, "run_finished": finished,
                "percent": round(pct, 4), "summary": self.run_summary, "timing": self._timing(now),
                "settings": dict(self.settings), "notices": list(self.notices),
                "output_folder": str(self.output_folder() or ""), "ffmpeg_problem": self.ffmpeg_problem(),
                "encoders": self.encoders, "encoder_active": self.active_encoder() if self.encoders else "",
            }

    def thumb_path(self, iid: str) -> Path | None:
        it = self.items.get(iid)
        return it.thumb if it and it.thumb and it.thumb.exists() else None

    def shutdown(self):
        self.stop()
        self.probe_pool.shutdown(wait=False, cancel_futures=True)
        self.save_settings()
        shutil.rmtree(self.thumb_dir, ignore_errors=True)
