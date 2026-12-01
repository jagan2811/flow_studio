"""Catch finished downloads and tell the waiting step which file is its own.

Two sources feed it:
  * Playwright download events. Each one is tied to the page that started it,
    so the Flow step and the remover step can never take each other's file.
    The file is saved into the Downloads folder under its own name.
  * A watcher on the Downloads folder, for any video that lands there some
    other way (for example a download Chrome handled itself). Such a file is
    handed to the step that has been waiting longest.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

from .util import AutomationError, safe_name, unique_path

log = logging.getLogger("flowauto")

VIDEO_EXTS = {".mp4", ".mov", ".webm", ".m4v"}


@dataclass
class DownloadResult:
    path: Path | None
    error: str | None = None
    t: float = field(default_factory=time.time)


class DownloadRouter:
    def __init__(self, downloads_dir: str | Path):
        self.dir = Path(downloads_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._queues: dict = {}
        self._unrouted: asyncio.Queue = asyncio.Queue()
        self._known: set[str] = set()
        self._tasks: set = set()
        self._watch_task: asyncio.Task | None = None

    # ------------------------------------------------------------- playwright events
    def attach(self, context) -> None:
        for p in context.pages:
            self._hook(p)
        context.on("page", self._hook)

    def _hook(self, page) -> None:
        if page in self._queues:
            return
        self._queues[page] = asyncio.Queue()
        page.on("download", lambda d, p=page: self._spawn(self._on_download(p, d)))

    def _spawn(self, coro) -> None:
        t = asyncio.ensure_future(coro)
        self._tasks.add(t)
        t.add_done_callback(self._tasks.discard)

    async def _on_download(self, page, download) -> None:
        q = self._queues.setdefault(page, asyncio.Queue())
        name = safe_name(download.suggested_filename)
        if Path(name).suffix.lower() not in VIDEO_EXTS:
            name += ".mp4"
        dest = unique_path(self.dir / name)
        self._known.add(str(dest).lower())
        log.info("Download started: %s", name)
        try:
            failure = await download.failure()          # waits until the download ends
        except Exception as e:
            failure = str(e)
        if failure:
            await q.put(DownloadResult(None, f"download failed: {failure}"))
            return
        try:
            await download.save_as(dest)
        except Exception as e:
            # Chrome probably saved it itself; the folder watcher will pick it up.
            log.warning("Could not copy download %s (%s); waiting for it in the Downloads folder", name, e)
            self._known.discard(str(dest).lower())
            return
        log.info("Download finished: %s", dest.name)
        await q.put(DownloadResult(dest))

    def drain(self, page) -> None:
        q = self._queues.get(page)
        while q is not None and not q.empty():
            q.get_nowait()

    # ------------------------------------------------------------- folder watcher
    def _scan(self) -> list[Path]:
        try:
            return [p for p in self.dir.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTS]
        except OSError:
            return []

    def start_watcher(self) -> None:
        if self._watch_task is None:
            self._watch_task = asyncio.ensure_future(self._watch())

    async def _watch(self) -> None:
        baseline = {str(p).lower() for p in self._scan()}
        sizes: dict[str, tuple[int, int]] = {}
        while True:
            for p in self._scan():
                key = str(p).lower()
                if key in baseline or key in self._known:
                    continue
                try:
                    size = p.stat().st_size
                except OSError:
                    continue
                prev = sizes.get(key)
                stable = prev[1] + 1 if prev and prev[0] == size and size > 0 else 0
                sizes[key] = (size, stable)
                if stable >= 2:                     # same size for ~2 s: finished
                    sizes.pop(key, None)
                    self._known.add(key)
                    log.info("New video in Downloads folder: %s", p.name)
                    await self._unrouted.put(DownloadResult(p))
            await asyncio.sleep(1.0)

    def stop(self) -> None:
        if self._watch_task:
            self._watch_task.cancel()
        for t in list(self._tasks):
            t.cancel()

    # ------------------------------------------------------------- waiting
    async def wait(self, page, timeout: float, since: float | None = None, poll=None, cancel: asyncio.Event | None = None) -> Path:
        """Wait for the next download started by `page` (or an unclaimed one in the folder)."""
        since = time.time() - 2 if since is None else since
        q = self._queues.setdefault(page, asyncio.Queue())
        end = time.monotonic() + timeout
        while True:
            for src in (q, self._unrouted):
                while not src.empty():
                    r = src.get_nowait()
                    if r.t < since:
                        continue                    # left over from an earlier step
                    if r.error:
                        raise AutomationError(r.error)
                    return r.path
            if cancel is not None and cancel.is_set():
                raise AutomationError("cancelled")
            if time.monotonic() > end:
                raise AutomationError(f"no download arrived within {int(timeout)} s")
            if poll is not None:
                try:
                    await poll()
                except Exception as e:
                    log.debug("poll during download wait failed: %s", e)
            await asyncio.sleep(0.5)
