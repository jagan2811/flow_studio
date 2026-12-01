"""Drive Google Flow: type a prompt, generate, then download the clip upscaled to 1080p."""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid

from .browser import is_flow_url
from .util import (AutomationError, FlowBlocked, FlowFlagged, GenerationFailed, count_text, first_visible,
                   nearest_visible, text_snippet)

log = logging.getLogger("flowauto")

# A clip is identified by its media URL (player src, thumbnail src or poster).
MEDIA_KEY_JS = """
const faKey = (e) => e.currentSrc || e.src || e.poster || (e.querySelector && (e.querySelector('source') || {}).src) || '';
const faBig = (e, minW) => { const r = e.getBoundingClientRect(); return r.width >= minW && r.height >= minW * 0.4; };
"""

SNAPSHOT_JS = MEDIA_KEY_JS + """
([sel, minW]) => {
  const out = [];
  for (const e of document.querySelectorAll(sel)) {
    e.dataset.faSeen = '1';
    const k = faKey(e);
    if (k) out.push(k);
  }
  return out;
}"""

# Newest-looking unseen clip: the top-left-most one wins.
FIND_NEW_JS = MEDIA_KEY_JS + """
([sel, minW, before, token]) => {
  let best = null, bestPos = null;
  for (const e of document.querySelectorAll(sel)) {
    if (e.dataset.faSeen || !faBig(e, minW)) continue;
    const k = faKey(e);
    if (!k || before.includes(k)) continue;
    const r = e.getBoundingClientRect();
    const pos = [Math.round(r.top / 40), r.left];
    if (!bestPos || pos[0] < bestPos[0] || (pos[0] === bestPos[0] && pos[1] < bestPos[1])) { best = e; bestPos = pos; }
  }
  if (!best) return null;
  document.querySelectorAll('[data-fa-target]').forEach(e => delete e.dataset.faTarget);
  best.dataset.faTarget = token;
  return faKey(best);
}"""


def _norm(text: str) -> str:
    return " ".join((text or "").lower().split())


# new tiles = grid cells that weren't there when the batch started (data-fa-old marks old ones)
_NEW_TILES_JS = "(sel) => [...document.querySelectorAll(sel)].filter(e => !e.dataset.faOld).length"

# tag the top-most new, untagged cell with this line's id
_TAG_NEW_TILE_JS = """([sel, id, before]) => {
  const fresh = [...document.querySelectorAll(sel)].filter(e => !e.dataset.faOld);
  if (fresh.length <= before) return false;
  const untagged = fresh.filter(e => !e.dataset.faLine);
  if (!untagged.length) return false;
  untagged.sort((a, b) => { const ra = a.getBoundingClientRect(), rb = b.getBoundingClientRect();
                            return Math.round(ra.top / 40) - Math.round(rb.top / 40) || ra.left - rb.left; });
  untagged[0].dataset.faLine = id;
  return true;
}"""

_TILE_STATE_JS = """([id, media, failRe, errSel]) => {
  const c = document.querySelector(`[data-fa-line="${id}"]`);
  if (!c) return 'missing';
  const t = (c.innerText || '').replace(/\\s+/g, ' ').trim();
  if ((errSel && c.querySelector(errSel)) || new RegExp(failRe, 'i').test(t)) return 'failed:' + t;
  const m =[...c.querySelectorAll(media)].find(e => (e.currentSrc || e.src || e.poster) && e.getBoundingClientRect().width > 60);
  return m ? 'ready' : 'progress';
}"""

_TAG_MEDIA_JS = """([id, media, token]) => {
  const c = document.querySelector(`[data-fa-line="${id}"]`);
  const m = c && [...c.querySelectorAll(media)].find(e => (e.currentSrc || e.src || e.poster) && e.getBoundingClientRect().width > 60);
  if (!m) return false;
  document.querySelectorAll('[data-fa-target]').forEach(e => delete e.dataset.faTarget);
  m.dataset.faTarget = token;
  return true;
}"""

_COUNT_NEW_READY_JS = """([sel, media]) => {
  document.querySelectorAll('[data-fa-ready-idx]').forEach(e => delete e.dataset.faReadyIdx);
  const ready = [...document.querySelectorAll(sel)].filter(e => !e.dataset.faOld &&
      [...e.querySelectorAll(media)].some(m => (m.currentSrc || m.src || m.poster)));
  ready.forEach((e, i) => e.dataset.faReadyIdx = String(i));
  return ready.length;
}"""

# swap tags: the cell that really holds this line's clip gets this id, and the cell we had
# tagged for it gets that cell's previous id (so the other line keeps track of its clip)
_RETAG_JS = """([id, k]) => {
  const right = document.querySelector(`[data-fa-ready-idx="${k}"]`);
  const wrong = document.querySelector(`[data-fa-line="${id}"]`);
  if (!right || right === wrong) return;
  const other = right.dataset.faLine;
  right.dataset.faLine = id;
  if (wrong) { if (other) wrong.dataset.faLine = other; else delete wrong.dataset.faLine; }
}"""


class FlowBot:
    def __init__(self, page, cfg, router, assist):
        self.page = page
        self.cfg = cfg
        self.S = cfg.flow_selectors
        self.router = router
        self.assist = assist            # async (message, awaitable) -> result

    # ------------------------------------------------------------- page state
    async def ensure_ready(self) -> None:
        page = self.page
        target = (self.cfg.flow_url or "").split("?")[0].rstrip("/")
        here = page.url.split("?")[0].rstrip("/")
        wrong_project = "/project/" in target and not here.startswith(target)
        if not is_flow_url(page.url, self.cfg) or wrong_project:
            await page.goto(self.cfg.flow_url, wait_until="domcontentloaded")
        if await first_visible(page, self.S["prompt_input"], timeout=20):
            return
        try:
            await self.assist(
                "Flow: sign in to Google in the Chrome window and open your Flow project "
                "(set Video, 16:9, Veo 3.1 and x1). I'll continue when the prompt box shows.",
                self._wait_prompt_box(self.cfg.assist_timeout_s))
        except AutomationError:
            # nothing was sent to Flow: stop the run without counting it against any line
            raise FlowBlocked("Flow isn't ready: sign in to Google in the Flow window and open your project, "
                              "then press Generate again. Nothing was sent, so no lines failed.")

    async def _wait_prompt_box(self, timeout):
        box = await first_visible(self.page, self.S["prompt_input"], timeout=timeout, poll=2)
        if not box:
            raise AutomationError("Flow prompt box never appeared")
        return box

    async def recover(self) -> None:
        """Get back to a clean project page after an error."""
        try:
            await self.page.keyboard.press("Escape")
            await self.page.reload(wait_until="domcontentloaded")
            await asyncio.sleep(3)
        except Exception as e:
            log.debug("recover failed: %s", e)

    async def _settings_text(self) -> str | None:
        trig = await first_visible(self.page, self.S.get("settings_trigger", []), timeout=3)
        if not trig:
            return None
        try:
            return " ".join((await trig.inner_text()).split())
        except Exception:
            return None

    def _settings_ok(self, text: str) -> bool:
        return (bool(re.search(self.S.get("settings_ok_regex", "."), text, re.I))
                and not re.search(self.S.get("settings_bad_regex", "(?!)"), text, re.I))

    async def check_settings(self) -> None:
        """Refuse to generate unless the settings chip shows video with one output."""
        text = await self._settings_text()
        if text is None:
            log.debug("settings chip not found; skipping the settings check")
            return
        if self._settings_ok(text):
            return

        async def wait_ok():
            while True:
                await asyncio.sleep(2)
                t = await self._settings_text()
                if t and self._settings_ok(t):
                    log.info("Flow settings now: %s", t)
                    return t

        try:
            await self.assist(
                f"Flow's settings chip shows \"{text}\". Click it and choose Video, Veo 3.1, 16:9 and x1. "
                "Nothing is generated until it does.", wait_ok())
        except AutomationError:
            raise FlowBlocked(f"Flow's settings aren't right (\"{text}\"): choose Video, Veo 3.1, 16:9 and x1, "
                              "then press Generate again. Nothing was sent, so no lines failed.")

    def _media_args(self):
        return [self.S.get("video_query", "video, img"), int(self.S.get("min_media_width", 160))]

    # ------------------------------------------------------------- main step
    async def generate(self, item, on_stage=None):
        """Generate the clip for `item` and return the downloaded 1080p file (in Downloads)."""
        await self.ensure_ready()
        await self.check_settings()
        page = self.page
        await page.evaluate("() => { window.scrollTo(0, 0); for (const e of document.querySelectorAll('*'))"
                            " { if (e.scrollTop > 0) e.scrollTop = 0; } }")
        await asyncio.sleep(1)
        before = await page.evaluate(SNAPSHOT_JS, self._media_args())
        fail_before = await count_text(page, self.S["failure_regex"])
        prog_before = await count_text(page, self.S["progress_regex"])

        box = await self._enter_prompt(item.prompt)
        await self._check_blockers()
        submitted = await self._submit(box, prog_before)

        token = uuid.uuid4().hex[:10]
        waiter = self._wait_new_video(before, fail_before, prog_before, token, self.cfg.generation_timeout_s)
        if submitted or not self.cfg.manual_assist:
            log.info("%s: generating in Flow...", item.label)
            await waiter
        else:
            log.warning("%s: couldn't confirm the prompt was submitted", item.label)
            await self.assist(f"Flow: press Generate for {item.label} if it hasn't started "
                              "(the prompt is already typed).", waiter)

        if on_stage:
            on_stage("upscaling")
        last = None
        for _ in range(2):
            try:
                return await self._download_upscaled(token)
            except AutomationError as e:
                last = e
                log.warning("%s: automatic 1080p download failed (%s)", item.label, e)
                await page.keyboard.press("Escape")
                await asyncio.sleep(2)
        if not self.cfg.manual_assist:
            raise last
        return await self.assist(
            f"Flow: download the newest clip ({item.label}) as 1080p / Upscaled. "
            "I'll pick the file up as soon as it downloads.",
            self.router.wait(page, self.cfg.assist_timeout_s, since=time.time()))

    # ------------------------------------------------------------- several clips at once
    async def generate_batch(self, items, on_stage=None) -> dict:
        """Submit up to 4 prompts back to back, let Flow generate them together, then download
        each at 1080p. Returns {line id: downloaded Path or Exception}.

        Each prompt's grid cell is tagged when it appears. Before a clip is downloaded, its prompt
        is read back with Flow's "Reuse prompt" button, so a clip can't be saved under the wrong line
        even if Flow re-orders or re-draws the grid."""
        await self.ensure_ready()
        await self.check_settings()
        page, S = self.page, self.S
        tiles = S.get("tile_query", "flow-grid-tile-container")
        await page.evaluate("() => { window.scrollTo(0, 0); for (const e of document.querySelectorAll('*'))"
                            " { if (e.scrollTop > 0) e.scrollTop = 0; } }")
        await page.evaluate("(sel) => document.querySelectorAll(sel).forEach(e => e.dataset.faOld = '1')", tiles)
        results: dict = {}
        submitted = []
        for it in items:
            flagged = await self._flagged_among(submitted)
            if flagged:
                raise FlowFlagged(self.flagged_message(flagged), results)
            try:
                box = await self._enter_prompt(it.prompt)
                await self._check_blockers()
                before = await page.evaluate(_NEW_TILES_JS, tiles)
                btn = await first_visible(page, S["submit_button"], timeout=5, enabled=True)
                if btn:
                    await btn.click()
                else:
                    await box.press("Control+Enter")
                tagged = False
                for _ in range(60):                 # the new cell appears within a few seconds
                    await asyncio.sleep(0.5)
                    if await page.evaluate(_TAG_NEW_TILE_JS, [tiles, it.id, before]):
                        tagged = True
                        break
                if not tagged:
                    results[it.id] = AutomationError("Flow didn't start this clip (no new tile appeared)")
                    continue
                submitted.append(it)
                if on_stage:
                    on_stage(it.id, "generating")
                log.info("%s: submitted to Flow (%d of %d)", it.label, len(submitted), len(items))
                await asyncio.sleep(1.0)
            except FlowBlocked:
                raise
            except AutomationError as e:
                results[it.id] = e

        pending = {it.id: it for it in submitted}
        end = time.monotonic() + self.cfg.generation_timeout_s + 60 * len(submitted)
        while pending and time.monotonic() < end:
            for iid, it in list(pending.items()):
                state = await page.evaluate(_TILE_STATE_JS, [iid, self._media_args()[0], S["failure_regex"],
                                                             S.get("error_tile", "")])
                if state.startswith("failed"):
                    if self._is_flagged(state[7:]):
                        raise FlowFlagged(self.flagged_message(state[7:]), results)
                    results[iid] = GenerationFailed(f"Flow reported a failure: {state[7:][:160] or 'unknown reason'}")
                    del pending[iid]
                elif state == "ready":
                    if on_stage:
                        on_stage(iid, "upscaling")
                    try:
                        results[iid] = await self._download_checked(it, pending | {iid: it})
                    except AutomationError as e:
                        results[iid] = e
                    del pending[iid]
            if pending:
                await asyncio.sleep(3)
        for iid in pending:
            results[iid] = AutomationError(f"no finished clip after {int(self.cfg.generation_timeout_s)} s")
        return results

    async def _read_tile_prompt(self, tile_sel: str) -> str:
        """Press the tile's "Reuse prompt" and read the prompt box (empty string if that doesn't work)."""
        page = self.page
        tile = page.locator(tile_sel).first
        try:
            await tile.hover()
            await asyncio.sleep(0.3)
            btn = tile.locator(", ".join(self.S.get("reuse_prompt_button", []))).first
            if not await btn.count():
                return ""
            await btn.click(timeout=4000)
            await asyncio.sleep(0.6)
            box = await first_visible(page, self.S["prompt_input"], timeout=3)
            return await self._box_text(box) if box else ""
        except Exception as e:
            log.debug("reuse prompt failed: %s", e)
            return ""

    async def _clear_prompt_box(self):
        box = await first_visible(self.page, self.S["prompt_input"], timeout=2)
        if box:
            await box.click()
            await self.page.keyboard.press("Control+A")
            await self.page.keyboard.press("Delete")

    async def _download_checked(self, it, candidates: dict):
        """Confirm the tagged tile holds this line's prompt, re-tag by prompt if not, then download."""
        page = self.page
        want = _norm(it.prompt)
        got = _norm(await self._read_tile_prompt(f"[data-fa-line='{it.id}']"))
        if got and not (got[:60] == want[:60]):
            # the grid moved: find the finished new tile whose prompt is this line's
            log.warning("%s: tagged tile holds another prompt; searching by prompt", it.label)
            n = await page.evaluate(_COUNT_NEW_READY_JS, [self.S.get("tile_query"), self._media_args()[0]])
            found = False
            for k in range(n):
                sel = f"[data-fa-ready-idx='{k}']"
                if _norm(await self._read_tile_prompt(sel))[:60] == want[:60]:
                    await page.evaluate(_RETAG_JS, [it.id, k])
                    found = True
                    break
            if not found:
                await self._clear_prompt_box()
                raise AutomationError("couldn't find this line's clip in the grid")
        await self._clear_prompt_box()
        token = uuid.uuid4().hex[:10]
        if not await page.evaluate(_TAG_MEDIA_JS, [it.id, self._media_args()[0], token]):
            raise AutomationError("the finished clip has no video")
        last = None
        for _ in range(2):
            try:
                return await self._download_upscaled(token)
            except AutomationError as e:
                last = e
                await page.keyboard.press("Escape")
                await asyncio.sleep(2)
        raise last

    # ------------------------------------------------------------- model and credits
    async def read_model(self) -> dict:
        """Open the settings popover briefly and read the selected model and credits per clip."""
        page, S = self.page, self.S
        trig = await first_visible(page, S.get("settings_trigger", []), timeout=3)
        if not trig:
            return {}
        out = {}
        try:
            await trig.click()
            m = await first_visible(page, S.get("model_button", []), timeout=4)
            if m:
                out["model"] = " ".join((await m.inner_text()).replace("arrow_drop_down", "").split())
            snippet = await text_snippet(page, S.get("credits_regex", "Generating will use"))
            mm = re.search(S.get("credits_regex", r"(\d+)"), snippet or "", re.I)
            if mm:
                out["credits"] = int(mm.group(1))
        finally:
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.3)
        return out

    # ------------------------------------------------------------- flagged by Google
    def _is_flagged(self, text: str) -> bool:
        return bool(re.search(self.S.get("flagged_regex", r"unusual activity"), text or "", re.I))

    @staticmethod
    def flagged_message(text: str = "") -> str:
        return ("Flow refused the clip: \"We noticed some unusual activity\". The run stopped and no more "
                "prompts were sent, so the lines are back to Ready. Google's checks flag automated use like this; "
                "trying again straight away can make it worse and may put the account at risk. "
                "Wait, then make a clip by hand in Flow to see if it works before using Generate again.")

    async def _flagged_among(self, items) -> str:
        """Text of a flagged failure among already-submitted clips, or ''."""
        for it in items:
            try:
                state = await self.page.evaluate(_TILE_STATE_JS, [it.id, self._media_args()[0], self.S["failure_regex"],
                                                                  self.S.get("error_tile", "")])
            except Exception:
                continue
            if state.startswith("failed") and self._is_flagged(state[7:]):
                return state[7:]
        return ""

    async def read_balance(self) -> dict:
        """Open the account panel (PRO badge) briefly and read the credits left and when they reset."""
        page, S = self.page, self.S
        btn = await first_visible(page, S.get("account_button", []), timeout=3)
        if not btn:
            return {}
        out = {}
        cd = page.locator(S.get("credits_display", "[aria-label='Credits display']")).first
        try:
            if not await cd.is_visible():
                await btn.click()
            await cd.wait_for(state="visible", timeout=5000)
            text = " ".join((await cd.inner_text()).split())
            m = re.search(r"([\d,]+)\s+Google Flow credits", text, re.I) or re.search(r"([\d,]+)", text)
            if m:
                out["balance"] = int(m.group(1).replace(",", ""))
            r = re.search(r"Resets?\s+on\s+(.+)$", text, re.I)
            if r:
                out["resets"] = r.group(1).strip()
            ai = page.locator(S.get("ai_credits_display", "[aria-label='AI credits display']")).first
            if await ai.count():
                m = re.search(r"([\d,]+)\s+AI credits", " ".join((await ai.inner_text()).split()), re.I)
                if m:
                    out["ai_balance"] = int(m.group(1).replace(",", ""))
        except Exception as e:
            log.debug("credit balance read failed: %s", e)
        finally:
            close = await first_visible(page, S.get("account_panel_close", []), timeout=1)
            if close:
                await close.click()
            elif await cd.is_visible():
                await page.keyboard.press("Escape")
            await asyncio.sleep(0.3)
        return out

    # ------------------------------------------------------------- pieces
    async def _box_text(self, box) -> str:
        try:
            t = await box.evaluate("e => (e.value !== undefined ? e.value : e.innerText) || ''")
        except Exception:
            return ""
        return " ".join(t.split())

    async def _enter_prompt(self, text: str):
        page = self.page
        box = await first_visible(page, self.S["prompt_input"], timeout=15)
        if not box:
            raise AutomationError("prompt box not found")
        await box.click()
        try:
            await box.fill(text)
        except Exception:
            pass
        await asyncio.sleep(0.4)
        if text[:40] not in await self._box_text(box):
            await box.click()
            await page.keyboard.press("Control+A")
            await page.keyboard.press("Delete")
            await page.keyboard.insert_text(text)
            await asyncio.sleep(0.4)
        if text[:40] not in await self._box_text(box):
            raise AutomationError("could not type the prompt into Flow")
        return box

    async def _check_blockers(self) -> None:
        """Stop when Flow shows a warning in place of the generate button."""
        await asyncio.sleep(0.8)                    # the bar updates after typing
        blk = await first_visible(self.page, self.S.get("blocker_buttons", []), timeout=0)
        if not blk:
            return
        label = (await blk.get_attribute("aria-label")) or (await blk.inner_text()) or "warning"
        raise FlowBlocked(f"Flow won't generate: {label.strip()}. "
                          "Check your Google AI credits, then press Start again.")

    async def _submit(self, box, prog_before: int) -> bool:
        page = self.page
        btn = await first_visible(page, self.S["submit_button"], timeout=5, enabled=True)
        if btn:
            await btn.click()
        else:
            await self._check_blockers()
            log.warning("Generate button not found; pressing Ctrl+Enter")
            await box.press("Control+Enter")
        typed = await self._box_text(box)
        for _ in range(20):
            await asyncio.sleep(1)
            if await count_text(page, self.S["progress_regex"]) > prog_before:
                return True
            now = await self._box_text(box)
            if not now or now != typed:
                return True
        return False

    async def _wait_new_video(self, before, fail_before, prog_before, token, timeout):
        """Wait for a clip tile that wasn't there before, and for generation progress to end.

        A new tile only counts once the progress figures ("37%") Flow shows while
        generating are gone again, so a thumbnail that merely loads late, or a
        placeholder tile, isn't taken for the finished clip.
        """
        page = self.page
        start = time.monotonic()
        end = start + timeout
        saw_progress = False
        while True:
            if await count_text(page, self.S["failure_regex"]) > fail_before:
                msg = await text_snippet(page, self.S["failure_regex"])
                if self._is_flagged(msg or ""):
                    raise FlowFlagged(self.flagged_message(msg))
                raise GenerationFailed(f"Flow reported a failure: {msg or 'unknown reason'}")
            in_progress = await count_text(page, self.S["progress_regex"]) > prog_before
            saw_progress |= in_progress
            settled = not in_progress and (saw_progress or time.monotonic() - start > 25)
            if settled:
                src = await page.evaluate(FIND_NEW_JS, [*self._media_args(), before, token])
                if src:
                    await asyncio.sleep(2)          # let the tile finish rendering
                    return src
            if time.monotonic() > end:
                raise AutomationError(f"no new clip after {int(timeout)} s")
            await asyncio.sleep(3)

    async def _download_upscaled(self, token: str):
        page = self.page
        tile = page.locator(f"[data-fa-target='{token}']").first
        if await tile.count() == 0:
            raise AutomationError("the new clip is no longer on the page")
        await tile.scroll_into_view_if_needed()
        await tile.hover()
        await asyncio.sleep(1.0)
        box = await tile.bounding_box()

        # 1) a download button on the tile, else 2) the tile's "more" menu, else 3) open the clip
        start = await nearest_visible(page, self.S["download_button"], box, max_dist=60)
        opened = False
        if not start:
            start = await nearest_visible(page, self.S["more_button"], box, max_dist=60)
        if not start:
            await tile.click()
            opened = True
            await asyncio.sleep(2.5)
            start = (await first_visible(page, self.S["download_button"])
                     or await first_visible(page, self.S["more_button"]))
        if not start:
            raise AutomationError("no download button or menu found for the new clip")

        t0 = time.time()
        self.router.drain(page)
        await start.click()
        await asyncio.sleep(0.8)
        # Walk the menus: click "Download" entries until the 1080p choice shows up.
        for _ in range(3):
            opt = await first_visible(page, self.S["upscale_option"], timeout=2)
            if opt:
                break
            item = await first_visible(page, self.S["download_menu_item"], timeout=2)
            if not item:
                break
            await item.click()
            await asyncio.sleep(0.8)
        else:
            opt = None
        if not opt:
            raise AutomationError("1080p choice not found in the download menu")
        await opt.click()
        log.info("Upscaling to 1080p and downloading...")

        clicked_toast = False

        async def toast():
            nonlocal clicked_toast
            if clicked_toast:
                return
            b = await first_visible(page, self.S["toast_download"])
            if b:
                clicked_toast = True
                await b.click()

        path = await self.router.wait(page, self.cfg.upscale_timeout_s, since=t0, poll=toast)
        if opened:
            await page.keyboard.press("Escape")
        return path
