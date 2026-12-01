"""Per-line processing status, saved as JSON in the output folder.

Statuses:
    pending     - needs a Flow generation
    generating  - Flow is working on it (reverted to pending if the app stops)
    raw_ready   - the 1080p Flow download is in <output>/_raw, waiting for watermark removal
    cleaning    - on the watermark remover (reverted to raw_ready if the app stops)
    done        - <output>/line_XXX.mp4 exists
    failed      - see 'error' and 'failed_stage'; Retry puts it back where it stopped
    skipped     - explainer card or no prompt
"""
from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Callable, Iterable

PENDING, GENERATING, RAW_READY, CLEANING, DONE, FAILED, SKIPPED = (
    "pending", "generating", "raw_ready", "cleaning", "done", "failed", "skipped")
ACTIVE = {GENERATING, CLEANING}
# Errors that weren't the line's fault (nothing reached Flow). Lines stuck with these go back to Ready on load.
NOT_LINE_FAULTS = {"manual step skipped"}
STATE_FILENAME = "flow_automation_state.json"


def _now() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


class StateStore:
    def __init__(self, path: Path, on_change: Callable[[str], None] | None = None):
        self.path = Path(path)
        self.on_change = on_change
        self._lock = threading.RLock()
        self.data: dict = {"version": 1, "items": {}}
        if self.path.exists():
            try:
                self.data = json.loads(self.path.read_text(encoding="utf-8"))
                self.data.setdefault("items", {})
            except (OSError, ValueError):
                broken = self.path.with_name(self.path.stem + f".broken-{int(time.time())}.json")
                self.path.replace(broken)

    # -- basic access -------------------------------------------------------
    def get(self, item_id: str) -> dict:
        with self._lock:
            return dict(self.data["items"].get(item_id, {}))

    def all(self) -> dict[str, dict]:
        with self._lock:
            return {k: dict(v) for k, v in self.data["items"].items()}

    def update(self, item_id: str, **fields) -> dict:
        with self._lock:
            rec = self.data["items"].setdefault(item_id, {"status": PENDING, "attempts": 0})
            rec.update(fields)
            rec["updated_at"] = _now()
            self._save()
            out = dict(rec)
        if self.on_change:
            self.on_change(item_id)
        return out

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    # -- bring the store in line with the prompts file and the disk ----------
    def sync(self, items: Iterable, out_dir: Path, prompts_file: str = "") -> None:
        out_dir = Path(out_dir)
        with self._lock:
            self.data["prompts_file"] = prompts_file
            store = self.data["items"]
            current = set()
            for p in items:
                current.add(p.id)
                rec = store.setdefault(p.id, {"status": PENDING, "attempts": 0})
                rec.update(label=p.label, number=p.number, section=p.section, kind=p.kind)
                rec.pop("orphan", None)
                if p.kind != "video":
                    rec.update(status=SKIPPED, note=p.note)
                    continue
                if rec.get("status") == SKIPPED:
                    rec.update(status=PENDING, note="")
                if rec.get("status") == FAILED and rec.get("error") in NOT_LINE_FAULTS:
                    # recorded by older versions when Flow wasn't ready (nothing was sent): not a real failure
                    rec.update(status=PENDING, attempts=0, error="", failed_stage="", note="")

                raw = rec.get("raw_path")
                raw_ok = bool(raw) and Path(raw).exists()
                final = out_dir / f"{p.id}.mp4"
                if not final.exists() and (out_dir / f"{p.label}.mp4").exists():
                    final = out_dir / f"{p.label}.mp4"       # e.g. "Line 01.mp4" saved by hand

                if rec.get("status") in ACTIVE:              # app stopped mid-step
                    rec["status"] = RAW_READY if raw_ok else PENDING
                if rec.get("status") == RAW_READY and not raw_ok:
                    rec.update(status=PENDING, note="raw download missing, will regenerate")
                if final.exists() and rec.get("status") != DONE and not rec.get("redo"):
                    rec.update(status=DONE, final_path=str(final), error="", note=f"found {final.name}")
                if rec.get("status") == DONE and final.exists() and rec.get("final_path") != str(final):
                    rec["final_path"] = str(final)
                if rec.get("status") == DONE and not final.exists():
                    rec.update(status=RAW_READY if raw_ok else PENDING, note="output file missing, will redo")
                gen = rec.get("generated_hash")
                rec["prompt_changed"] = bool(gen) and gen != p.prompt_hash
            for k, rec in store.items():
                if k not in current:
                    rec["orphan"] = True
            self._save()

    # -- user actions --------------------------------------------------------
    def reset_failed(self, ids: Iterable[str] | None = None) -> list[str]:
        """Put failed items back at the stage where they stopped."""
        changed = []
        with self._lock:
            for k, rec in self.data["items"].items():
                if ids is not None and k not in ids:
                    continue
                if rec.get("status") == FAILED:
                    raw = rec.get("raw_path")
                    rec["status"] = RAW_READY if raw and Path(raw).exists() else PENDING
                    rec.update(attempts=0, error="", note="queued for retry")
                    changed.append(k)
            self._save()
        for k in changed:
            if self.on_change:
                self.on_change(k)
        return changed

    def reset(self, ids: Iterable[str], keep_raw: bool) -> list[str]:
        """Regenerate (keep_raw=False) or only redo watermark removal (keep_raw=True)."""
        changed = []
        with self._lock:
            for k in ids:
                rec = self.data["items"].get(k)
                if not rec or rec.get("status") == SKIPPED:
                    continue
                raw = rec.get("raw_path")
                if keep_raw and raw and Path(raw).exists():
                    rec["status"] = RAW_READY
                else:
                    rec["status"] = PENDING
                    rec.pop("generated_hash", None)
                rec.update(attempts=0, error="", note="reset by you", redo=True)
                changed.append(k)
            self._save()
        for k in changed:
            if self.on_change:
                self.on_change(k)
        return changed
