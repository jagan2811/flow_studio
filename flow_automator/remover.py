"""Drive geminiwatermarkremover.io/video.

The site cleans the video inside the browser (nothing is uploaded to a server):
choose file -> "Start local cleanup" -> wait -> "Download MP4".
"""
from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

from .util import AutomationError, count_text, first_visible, text_snippet

log = logging.getLogger("flowauto")


async def _try_click(el, timeout_ms: int = 8000) -> bool:
    try:
        await el.click(timeout=timeout_ms)
        return True
    except Exception as e:
        log.debug("click failed: %s", e)
        return False


class RemoverBot:
    def __init__(self, page, cfg, router):
        self.page = page
        self.cfg = cfg
        self.S = cfg.remover_selectors
        self.router = router

    async def clean(self, raw_path: Path) -> tuple[Path, bool]:
        """Return (cleaned file in Downloads, False) or (raw_path, True) when the original is kept."""
        page, S = self.page, self.S
        await page.goto(self.cfg.remover_url, wait_until="domcontentloaded")
        await page.bring_to_front()
        inp = page.locator(S["file_input"]).first
        await inp.wait_for(state="attached", timeout=60_000)
        err0 = await count_text(page, S["error_regex"])
        nowm0 = await count_text(page, S["no_watermark_regex"])

        await inp.set_input_files(str(raw_path))
        btn = await first_visible(page, S["process_button"], timeout=180, enabled=True)
        if not btn:
            raise AutomationError("'Start local cleanup' never became available")
        await btn.click()
        log.info("Removing watermark from %s...", Path(raw_path).name)

        end = time.monotonic() + self.cfg.cleanup_timeout_s
        while True:
            # 1) "No Gemini watermark detected" pop-up (never click its paid "Remove with AI")
            if await count_text(page, S["no_watermark_regex"]) > nowm0:
                if self.cfg.no_watermark_action == "copy_original":
                    log.warning("No watermark detected, keeping the original file")
                    await page.keyboard.press("Escape")
                    return Path(raw_path), True
                anyway = await first_visible(page, S["process_anyway"], enabled=True)
                if anyway and await _try_click(anyway):
                    log.warning("Site didn't detect a watermark: processing locally anyway")
                    await asyncio.sleep(1.5)
                    nowm0 = await count_text(page, S["no_watermark_regex"])
                    continue

            # 2) finished: the download button becomes enabled
            dl = await first_visible(page, S["download_button"], enabled=True)
            if dl:
                t0 = time.time()
                self.router.drain(page)
                if await _try_click(dl):
                    return await self.router.wait(page, 180, since=t0), False

            if await count_text(page, S["error_regex"]) > err0:
                msg = await text_snippet(page, S["error_regex"])
                raise AutomationError(f"watermark remover error: {msg}")

            resume = await first_visible(page, S["resume_button"], enabled=True)
            if resume:
                await _try_click(resume)

            if time.monotonic() > end:
                raise AutomationError(f"watermark removal did not finish in {self.cfg.cleanup_timeout_s} s")
            await asyncio.sleep(2)
