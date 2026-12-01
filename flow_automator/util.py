"""Small helpers shared by the Flow and watermark-remover automation."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import struct
import time
from pathlib import Path

log = logging.getLogger("flowauto")


class AutomationError(Exception):
    """A page did not behave as expected (control missing, timeout, ...)."""


class GenerationFailed(AutomationError):
    """Flow itself reported that the generation failed or was refused."""


class FlowBlocked(AutomationError):
    """Flow won't generate at all (for example not enough credits). Stops the whole run."""


class FlowFlagged(FlowBlocked):
    """Flow refused clips for "unusual activity". Stops the run at once with no retries, since more
    requests would only make it worse. `results` holds clips that did finish before that."""

    def __init__(self, msg: str, results: dict | None = None):
        super().__init__(msg)
        self.results = results or {}


# --------------------------------------------------------------------------- locators
async def _visible_matches(page, selectors, enabled=False, cap=30, limit=None) -> list:
    if isinstance(selectors, str):
        selectors = [selectors]
    found = []
    for sel in selectors:
        try:
            loc = page.locator(sel)
            n = min(await loc.count(), cap)
        except Exception as e:                      # invalid selector, navigation...
            log.debug("selector %r failed: %s", sel, e)
            continue
        for i in range(n):
            el = loc.nth(i)
            try:
                if await el.is_visible() and (not enabled or await el.is_enabled()):
                    found.append(el)
                    if limit and len(found) >= limit:
                        return found
            except Exception:
                continue
    return found


async def first_visible(page, selectors, timeout: float = 0.0, enabled: bool = False, poll: float = 0.4):
    """First visible element matching any selector (tried in order), or None after timeout seconds."""
    end = time.monotonic() + timeout
    while True:
        found = await _visible_matches(page, selectors, enabled, limit=1)
        if found:
            return found[0]
        if time.monotonic() >= end:
            return None
        await asyncio.sleep(poll)


async def nearest_visible(page, selectors, ref_box: dict | None, max_dist: float | None = None):
    """Visible element closest to ref_box (distance 0 when inside it)."""
    best, best_d = None, None
    for el in await _visible_matches(page, selectors, limit=1 if ref_box is None else None):
        if ref_box is None:
            return el
        try:
            b = await el.bounding_box()
        except Exception:
            continue
        if not b:
            continue
        cx, cy = b["x"] + b["width"] / 2, b["y"] + b["height"] / 2
        dx = max(ref_box["x"] - cx, 0, cx - (ref_box["x"] + ref_box["width"]))
        dy = max(ref_box["y"] - cy, 0, cy - (ref_box["y"] + ref_box["height"]))
        d = (dx * dx + dy * dy) ** 0.5
        if best_d is None or d < best_d:
            best, best_d = el, d
    if best is not None and max_dist is not None and best_d > max_dist:
        return None
    return best


async def count_text(page, pattern: str) -> int:
    """How many times a regex matches the page's visible text."""
    try:
        return await page.evaluate(
            "(p) => { try { return (document.body.innerText.match(new RegExp(p, 'gi')) || []).length }"
            " catch (e) { return 0 } }", pattern)
    except Exception:
        return 0


async def text_snippet(page, pattern: str, width: int = 200) -> str:
    """The last line of page text that matches the regex (newest message), shortened."""
    try:
        return await page.evaluate(
            "([p, w]) => { const re = new RegExp(p, 'i');"
            " const hits = document.body.innerText.split('\\n').map(s => s.trim()).filter(s => re.test(s));"
            " return hits.length ? hits[hits.length - 1].slice(0, w) : '' }",
            [pattern, width])
    except Exception:
        return ""


# --------------------------------------------------------------------------- diagnostics
DUMP_JS = """() => {
  const q = 'button,[role=button],[role=menuitem],[role=option],[role=textbox],[role=alert],[role=status],' +
            'a,input,textarea,select,[contenteditable=true],video,img';
  return [...document.querySelectorAll(q)].slice(0, 2000).map(e => {
    const r = e.getBoundingClientRect();
    const cls = typeof e.className === 'string' ? e.className : '';
    return {tag: e.tagName.toLowerCase(), role: e.getAttribute('role'), aria: e.getAttribute('aria-label'),
            text: (e.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 100), id: e.id, cls: cls.slice(0, 120),
            type: e.getAttribute('type'), placeholder: e.getAttribute('placeholder'), disabled: !!e.disabled,
            src: (e.currentSrc || e.src || e.href || '').slice(0, 160), visible: !!(r.width && r.height),
            box: [r.x, r.y, r.width, r.height].map(Math.round)};
  });
}"""


async def dump_page(page, folder: Path, name: str) -> Path:
    """Save a screenshot, the HTML and a list of controls; used to fix selectors."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    stem = folder / f"{name}_{time.strftime('%Y%m%d_%H%M%S')}"
    try:
        await page.screenshot(path=str(stem) + ".png", full_page=False)
    except Exception as e:
        log.debug("screenshot failed: %s", e)
    try:
        Path(str(stem) + ".html").write_text(await page.content(), encoding="utf-8")
        controls = await page.evaluate(DUMP_JS)
        Path(str(stem) + "_controls.json").write_text(
            json.dumps({"url": page.url, "controls": controls}, indent=1, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log.debug("dump failed: %s", e)
    return stem


# --------------------------------------------------------------------------- files
_BAD_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def safe_name(name: str, default: str = "download.mp4") -> str:
    name = _BAD_CHARS.sub("_", (name or "").strip()).strip(". ")
    return name or default


def unique_path(path: Path) -> Path:
    path = Path(path)
    if not path.exists():
        return path
    for i in range(1, 10000):
        cand = path.with_name(f"{path.stem} ({i}){path.suffix}")
        if not cand.exists():
            return cand
    raise OSError(f"no free name for {path}")


def video_size(path: str | os.PathLike) -> tuple[int, int] | None:
    """Width and height of the first video track of an MP4/MOV, read from its tkhd box."""
    try:
        with open(path, "rb") as f:
            end_all = os.fstat(f.fileno()).st_size

            def boxes(start, end):
                pos = start
                while pos + 8 <= end:
                    f.seek(pos)
                    size, typ = struct.unpack(">I4s", f.read(8))
                    head = 8
                    if size == 1:
                        size = struct.unpack(">Q", f.read(8))[0]
                        head = 16
                    elif size == 0:
                        size = end - pos
                    if size < head:
                        return
                    yield typ, pos + head, pos + size
                    pos += size

            for t, s, e in boxes(0, end_all):
                if t != b"moov":
                    continue
                for t2, s2, e2 in boxes(s, e):
                    if t2 != b"trak":
                        continue
                    for t3, s3, e3 in boxes(s2, e2):
                        if t3 == b"tkhd" and e3 - s3 >= 8:
                            f.seek(e3 - 8)
                            w, h = struct.unpack(">II", f.read(8))
                            w, h = w >> 16, h >> 16
                            if w and h:
                                return w, h
    except (OSError, struct.error):
        return None
    return None
