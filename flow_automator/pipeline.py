"""Run the whole job list: Flow generation -> 1080p download -> watermark removal -> rename.

Two workers share one Chrome:
  * the Flow worker generates and downloads one line at a time;
  * the cleanup worker takes finished downloads through the watermark remover.
With parallel_cleanup off, the Flow worker waits for each cleanup to finish.
"""
from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path

from playwright.async_api import async_playwright

from . import state as st
from .browser import connect, ensure_chrome, find_or_open
from .delogo import detect_marks, marks_label, probe, remove_mark, upscale_size
from .downloads import DownloadRouter
from .flow import FlowBot
from .remover import RemoverBot
from .util import AutomationError, FlowBlocked, dump_page, unique_path, video_size

log = logging.getLogger("flowauto")


class LocalMarkRemover:
    """Same interface as RemoverBot, but hides the "Veo" mark with ffmpeg on this PC."""
    page = None

    def __init__(self, cfg):
        self.cfg = cfg

    async def clean(self, raw_path: Path) -> tuple[Path, bool]:
        raw_path = Path(raw_path)
        dst = raw_path.with_name(raw_path.stem.replace("_raw", "") + "_clean.mp4")
        info = await asyncio.to_thread(probe, raw_path, None, self.cfg)
        marks = await asyncio.to_thread(detect_marks, raw_path, self.cfg, info)
        upscale = self.cfg.upscale_4k and upscale_size(int(info["width"]), int(info["height"])) is not None
        if not marks and not upscale:
            log.warning("No Veo text or Gemini sparkle found in %s; keeping it as it is", raw_path.name)
            return raw_path, True
        what = marks_label(marks) if marks else "no mark found"
        log.info("%s: %s%s (ffmpeg)...", raw_path.name, what, ", upscaling to 4K" if upscale else "")
        await asyncio.to_thread(lambda: remove_mark(raw_path, dst, self.cfg, info=info, marks=marks, upscale=upscale))
        return dst, False


class Pipeline:
    def __init__(self, cfg, prompts, store: st.StateStore, emit=None, only_ids=None):
        self.cfg = cfg
        self.prompts = prompts
        self.store = store
        self.emit = emit or (lambda *a: None)
        self.only_ids = set(only_ids) if only_ids else None
        self.out = cfg.resolved_output_dir()
        self.raw_dir = self.out / "_raw"
        self.diag_dir = self.out / "_diagnostics"
        self.loop: asyncio.AbstractEventLoop | None = None
        self._stop: asyncio.Event | None = None
        self._assist_cancel: asyncio.Event | None = None
        self._tasks: list[asyncio.Task] = []

    # ------------------------------------------------------------- control (thread-safe)
    def request_stop(self) -> None:
        if self.loop and self._stop:
            self.loop.call_soon_threadsafe(self._stop.set)

    def request_abort(self) -> None:
        if self.loop:
            self.loop.call_soon_threadsafe(lambda: [t.cancel() for t in self._tasks])

    def skip_manual_step(self) -> None:
        if self.loop and self._assist_cancel:
            self.loop.call_soon_threadsafe(self._assist_cancel.set)

    # ------------------------------------------------------------- manual assist
    async def assist(self, message: str, waiter):
        if not self.cfg.manual_assist:
            if asyncio.iscoroutine(waiter):
                waiter.close()
            raise AutomationError(f"needs a manual step: {message}")
        self._assist_cancel.clear()
        log.warning("MANUAL STEP: %s", message)
        self.emit("assist", message)
        wt = asyncio.ensure_future(waiter)
        ct = asyncio.ensure_future(self._assist_cancel.wait())
        try:
            done, _ = await asyncio.wait({wt, ct}, return_when=asyncio.FIRST_COMPLETED)
            if wt in done:
                return wt.result()
            raise AutomationError("manual step skipped")
        finally:
            for t in (wt, ct):
                if not t.done():
                    t.cancel()
            self.emit("assist", None)

    # ------------------------------------------------------------- run
    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        self._stop = asyncio.Event()
        self._assist_cancel = asyncio.Event()
        for d in (self.out, self.raw_dir):
            d.mkdir(parents=True, exist_ok=True)

        todo = []
        for p in self.prompts:
            if p.kind != "video" or (self.only_ids and p.id not in self.only_ids):
                continue
            if self.store.get(p.id).get("status") in (st.PENDING, st.RAW_READY):
                todo.append(p)
        gen_items = [p for p in todo if self.store.get(p.id)["status"] == st.PENDING]
        clean_items = [p for p in todo if self.store.get(p.id)["status"] == st.RAW_READY]
        if not todo:
            log.info("Nothing to do: every selected line is done, skipped or failed (use Retry failed).")
            return
        log.info("To do: %d to generate, %d waiting for watermark removal", len(gen_items), len(clean_items))
        if not self.cfg.remove_watermark:
            for p in clean_items:                    # nothing to clean: just finish them
                self._finalize(p, Path(self.store.get(p.id)["raw_path"]), copy=True)
            clean_items = []

        cleaning = self.cfg.remove_watermark and bool(gen_items or clean_items)
        use_site = cleaning and self.cfg.watermark_method == "website"
        if not gen_items and not use_site:
            # nothing needs the browser: clean the waiting downloads locally
            await self._run_workers(None, [], clean_items, LocalMarkRemover(self.cfg) if cleaning else None)
            self._summary()
            return

        await asyncio.to_thread(ensure_chrome, self.cfg, [self.cfg.flow_url])
        async with async_playwright() as pw:
            browser, context = await connect(pw, self.cfg)
            router = DownloadRouter(self.cfg.downloads_dir)
            router.attach(context)
            router.start_watcher()
            try:
                flow_bot = cleaner = None
                if gen_items:
                    page = await find_or_open(browser, context, self.cfg, "flow")
                    flow_bot = FlowBot(page, self.cfg, router, self.assist)
                if use_site:
                    page = await find_or_open(browser, context, self.cfg, "remover", new_window=True)
                    cleaner = RemoverBot(page, self.cfg, router)
                elif cleaning:
                    cleaner = LocalMarkRemover(self.cfg)
                await self._run_workers(flow_bot, gen_items, clean_items, cleaner)
            finally:
                router.stop()
        self._summary()

    async def _run_workers(self, flow_bot, gen_items, clean_items, cleaner) -> None:
        queue: asyncio.Queue = asyncio.Queue()
        for p in clean_items:
            queue.put_nowait(p)
        self._tasks = [asyncio.ensure_future(self._flow_worker(flow_bot, gen_items, queue))]
        if cleaner:
            self._tasks.append(asyncio.ensure_future(self._clean_worker(cleaner, queue)))
        results = await asyncio.gather(*self._tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, asyncio.CancelledError):
                log.warning("Run aborted.")
            elif isinstance(r, BaseException):
                log.error("Worker crashed: %r", r)

    def _summary(self) -> None:
        counts: dict[str, int] = {}
        for rec in self.store.all().values():
            if not rec.get("orphan"):
                counts[rec.get("status", "?")] = counts.get(rec.get("status", "?"), 0) + 1
        log.info("Run finished: %s", ", ".join(f"{v} {k}" for k, v in sorted(counts.items())))

    # ------------------------------------------------------------- Flow worker
    async def _flow_worker(self, bot, items, queue) -> None:
        n = max(1, min(4, int(getattr(self.cfg, "flow_parallel", 1) or 1)))
        if bot and n > 1:
            return await self._flow_worker_batched(bot, items, queue, n)
        streak = 0
        try:
            if bot and not self.cfg.parallel_cleanup and self.cfg.remove_watermark:
                await queue.join()                   # finish leftovers first
            for p in items:
                if self._stop.is_set():
                    log.info("Stopped before %s.", p.label)
                    break
                if self.store.get(p.id).get("status") != st.PENDING:
                    continue
                ok = await self._generate(bot, p)
                if ok:
                    streak = 0
                    if self.cfg.remove_watermark:
                        await queue.put(p)
                        if not self.cfg.parallel_cleanup:
                            await queue.join()
                    else:
                        self._finalize(p, Path(self.store.get(p.id)["raw_path"]), copy=True)
                elif self._stop.is_set():
                    break
                else:
                    streak += 1
                    if streak >= self.cfg.max_consecutive_failures:
                        log.error("%d lines failed in a row; pausing the run so it doesn't burn credits. "
                                  "Check the Flow window, then press Start.", streak)
                        self._stop.set()
                        break
                await asyncio.sleep(self.cfg.pause_between_prompts_s)
        finally:
            queue.put_nowait(None)                   # tells the cleanup worker to finish

    async def _flow_worker_batched(self, bot, items, queue, n: int) -> None:
        """Send up to n prompts to Flow at a time; failed ones go back in the queue until their tries run out."""
        todo = list(items)
        streak = 0
        try:
            while todo and not self._stop.is_set():
                group = []
                while todo and len(group) < n:
                    p = todo.pop(0)
                    if self.store.get(p.id).get("status") == st.PENDING:
                        group.append(p)
                if not group:
                    break
                for p in group:
                    rec = self.store.get(p.id)
                    self.store.update(p.id, status=st.GENERATING, stage="generating",
                                      attempts=rec.get("attempts", 0) + 1, error="", note="")
                log.info("Batch of %d: %s", len(group), ", ".join(p.label for p in group))
                blocked = False
                try:
                    res = await bot.generate_batch(group, on_stage=lambda pid, s: self.store.update(pid, stage=s))
                except asyncio.CancelledError:
                    for p in group:
                        self.store.update(p.id, status=st.PENDING, stage="", note="aborted")
                    raise
                except FlowBlocked as e:
                    # keep clips that finished before Flow stopped; the rest go back to Ready, tries not used
                    res = {k: v for k, v in (getattr(e, "results", None) or {}).items() if isinstance(v, (str, Path))}
                    for p in group:
                        if p.id not in res:
                            rec = self.store.get(p.id)
                            self.store.update(p.id, status=st.PENDING, stage="",
                                              attempts=max(0, rec.get("attempts", 1) - 1), note=str(e)[:200])
                    log.error("%s", e)
                    self.emit("notice", str(e))
                    self._stop.set()
                    if not res:
                        break
                    blocked = True
                except Exception as e:
                    log.error("batch failed: %s", e)
                    await self._diagnose(bot.page, "batch_flow")
                    res = {p.id: e for p in group}
                any_ok, any_bad = False, False
                for p in group:
                    r = res.get(p.id)
                    if blocked and not isinstance(r, (str, Path)):
                        continue
                    if isinstance(r, (str, Path)):
                        raw = self._store_raw(p, Path(r))
                        self.store.update(p.id, status=st.RAW_READY, stage="", raw_path=str(raw),
                                          generated_hash=p.prompt_hash, prompt_changed=False,
                                          resolution=self._check_resolution(p, raw),
                                          generated_at=time.strftime("%Y-%m-%d %H:%M:%S"))
                        log.info("%s: 1080p download saved as %s", p.label, raw.name)
                        any_ok = True
                        if self.cfg.remove_watermark:
                            await queue.put(p)
                        else:
                            self._finalize(p, raw, copy=True)
                        continue
                    any_bad = True
                    err = (str(r) if r is not None else "") or "no result"
                    tries = self.store.get(p.id).get("attempts", 1)
                    if tries < self.cfg.max_attempts:
                        log.warning("%s: %s (will retry)", p.label, err)
                        self.store.update(p.id, status=st.PENDING, stage="", note=f"retrying: {err}"[:200])
                        todo.append(p)
                    else:
                        log.error("%s: %s", p.label, err)
                        self.store.update(p.id, status=st.FAILED, stage="", failed_stage="generate", error=err)
                if self.cfg.remove_watermark and not self.cfg.parallel_cleanup:
                    await queue.join()
                if blocked:
                    break
                streak = 0 if any_ok else streak + 1
                if streak >= self.cfg.max_consecutive_failures:
                    log.error("%d batches failed in a row; pausing the run so it doesn't burn credits.", streak)
                    self._stop.set()
                    break
                if any_bad:
                    await bot.recover()
                await asyncio.sleep(self.cfg.pause_between_prompts_s)
        finally:
            queue.put_nowait(None)

    async def _generate(self, bot, p) -> bool:
        last = ""
        for attempt in range(1, self.cfg.max_attempts + 1):
            rec = self.store.get(p.id)
            self.store.update(p.id, status=st.GENERATING, stage="generating",
                              attempts=rec.get("attempts", 0) + 1, error="", note="")
            log.info("%s: attempt %d - %s", p.label, attempt, p.prompt[:90])
            try:
                got = await bot.generate(p, on_stage=lambda s: self.store.update(p.id, stage=s))
                raw = self._store_raw(p, Path(got))
                self.store.update(p.id, status=st.RAW_READY, stage="", raw_path=str(raw),
                                  generated_hash=p.prompt_hash, prompt_changed=False,
                                  resolution=self._check_resolution(p, raw), generated_at=time.strftime("%Y-%m-%d %H:%M:%S"))
                log.info("%s: 1080p download saved as %s", p.label, raw.name)
                return True
            except asyncio.CancelledError:
                self.store.update(p.id, status=st.PENDING, stage="", note="aborted")
                raise
            except FlowBlocked as e:
                # nothing was generated: not this line's fault, so don't count it as a failure
                self.store.update(p.id, status=st.PENDING, stage="", attempts=rec.get("attempts", 0), note=str(e))
                log.error("%s", e)
                self.emit("notice", str(e))
                self._stop.set()
                return False
            except Exception as e:
                last = str(e) or repr(e)
                log.error("%s: generation attempt %d failed: %s", p.label, attempt, last)
                await self._diagnose(bot.page, p.id + "_flow")
                await bot.recover()
        self.store.update(p.id, status=st.FAILED, stage="", failed_stage="generate", error=last)
        return False

    def _store_raw(self, p, src: Path) -> Path:
        dest = self.raw_dir / f"{p.id}_raw{src.suffix.lower() or '.mp4'}"
        if dest.exists():
            dest.unlink()
        shutil.move(str(src), dest)
        return dest

    def _check_resolution(self, p, path: Path) -> str:
        size = video_size(path)
        if not size:
            return "unknown"
        w, h = size
        if min(w, h) < self.cfg.expected_height * 0.95:
            log.warning("%s: download is %dx%d, not %dp. Check the download choice in Flow.",
                        p.label, w, h, self.cfg.expected_height)
        return f"{w}x{h}"

    # ------------------------------------------------------------- cleanup worker
    async def _clean_worker(self, bot, queue) -> None:
        while True:
            p = await queue.get()
            try:
                if p is None:
                    return
                if self._stop.is_set():
                    continue                         # stays raw_ready for next run
                await self._clean(bot, p)
            finally:
                queue.task_done()

    async def _clean(self, bot, p) -> bool:
        last = ""
        for attempt in range(1, self.cfg.max_attempts + 1):
            rec = self.store.get(p.id)
            raw = Path(rec.get("raw_path", ""))
            if not raw.exists():
                self.store.update(p.id, status=st.PENDING, note="raw download missing, will regenerate")
                return False
            self.store.update(p.id, status=st.CLEANING, stage="removing watermark", error="")
            try:
                cleaned, kept_original = await bot.clean(raw)
                self._finalize(p, cleaned, copy=kept_original)
                return True
            except asyncio.CancelledError:
                self.store.update(p.id, status=st.RAW_READY, stage="", note="aborted")
                raise
            except Exception as e:
                last = str(e) or repr(e)
                log.error("%s: watermark removal attempt %d failed: %s", p.label, attempt, last)
                if getattr(bot, "page", None) is not None:
                    await self._diagnose(bot.page, p.id + "_remover")
        self.store.update(p.id, status=st.FAILED, stage="", failed_stage="watermark", error=last)
        return False

    # ------------------------------------------------------------- finishing
    def _finalize(self, p, src: Path, copy: bool = False) -> None:
        dest = self.out / f"{p.id}.mp4"
        if dest.exists():
            old = self.out / "_replaced"
            old.mkdir(exist_ok=True)
            shutil.move(str(dest), unique_path(old / f"{p.id}_{time.strftime('%Y%m%d_%H%M%S')}.mp4"))
        if copy:
            shutil.copy2(src, dest)
        else:
            shutil.move(str(src), dest)
        rec = self.store.get(p.id)
        if not self.cfg.keep_raw and rec.get("raw_path") and Path(rec["raw_path"]).exists():
            Path(rec["raw_path"]).unlink()
        self.store.update(p.id, status=st.DONE, stage="", final_path=str(dest), error="", note="",
                          redo=False, finished_at=time.strftime("%Y-%m-%d %H:%M:%S"))
        log.info("%s: done -> %s", p.label, dest)

    async def _diagnose(self, page, name: str) -> None:
        try:
            stem = await dump_page(page, self.diag_dir, name)
            log.info("Saved page snapshot for troubleshooting: %s.*", stem)
        except Exception as e:
            log.debug("diagnostics failed: %s", e)


async def dump_open_pages(cfg) -> list[str]:
    """Save snapshots of the Flow and remover pages (to tune selectors in config.json)."""
    from .browser import debug_port_open, is_flow_url, is_remover_url
    if not debug_port_open(cfg.debug_port):
        raise RuntimeError("Chrome isn't running yet. Click 'Open Chrome' first.")
    folder = cfg.resolved_output_dir() / "_diagnostics"
    saved = []
    async with async_playwright() as pw:
        _, context = await connect(pw, cfg)
        for page in context.pages:
            if is_flow_url(page.url, cfg):
                saved.append(str(await dump_page(page, folder, "flow_manual")))
            elif is_remover_url(page.url, cfg):
                saved.append(str(await dump_page(page, folder, "remover_manual")))
    return saved
