"""Start the user's real Chrome (own profile, debugging port) and attach Playwright to it.

A normally started Chrome is used instead of a Playwright-launched one because
Google sign-in refuses browsers that are flagged as automated.
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import time
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("flowauto")

FLOW_HOSTS = ("labs.google", "flow.google")

# Keep background windows running at full speed: the remover stalls when throttled.
CHROME_FLAGS = [
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-background-timer-throttling",
    "--disable-renderer-backgrounding",
    "--disable-backgrounding-occluded-windows",
]


def find_chrome(configured: str = "") -> str:
    if configured and Path(configured).exists():
        return configured
    candidates = []
    for base in (os.environ.get("PROGRAMFILES"), os.environ.get("PROGRAMFILES(X86)"), os.environ.get("LOCALAPPDATA")):
        if base:
            candidates.append(Path(base) / "Google/Chrome/Application/chrome.exe")
    try:
        import winreg
        for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            try:
                with winreg.OpenKey(hive, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe") as k:
                    candidates.append(Path(winreg.QueryValue(k, None)))
            except OSError:
                pass
    except ImportError:
        pass
    for base in (os.environ.get("PROGRAMFILES(X86)"), os.environ.get("PROGRAMFILES")):
        if base:
            candidates.append(Path(base) / "Microsoft/Edge/Application/msedge.exe")
    for c in candidates:
        if c.exists():
            return str(c)
    raise FileNotFoundError("Chrome was not found. Set chrome_path in config.json.")


def debug_port_open(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1.5) as r:
            json.load(r)
            return True
    except Exception:
        return False


def ensure_chrome(cfg, urls: list[str] | None = None) -> bool:
    """Start Chrome with the app's profile if it is not already listening. Returns True if started."""
    if debug_port_open(cfg.debug_port):
        return False
    exe = find_chrome(cfg.chrome_path)
    Path(cfg.chrome_profile_dir).mkdir(parents=True, exist_ok=True)
    args = [exe, f"--remote-debugging-port={cfg.debug_port}", f"--user-data-dir={cfg.chrome_profile_dir}",
            *CHROME_FLAGS, *(urls or [])]
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    subprocess.Popen(args, creationflags=flags, close_fds=True,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    log.info("Started Chrome (%s) with profile %s", Path(exe).name, cfg.chrome_profile_dir)
    for _ in range(60):
        if debug_port_open(cfg.debug_port):
            return True
        time.sleep(0.5)
    raise RuntimeError(f"Chrome did not open its debugging port {cfg.debug_port}. "
                       "Close every Chrome window that uses the app profile and try again.")


async def connect(pw, cfg):
    browser = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{cfg.debug_port}")
    context = browser.contexts[0] if browser.contexts else await browser.new_context()
    return browser, context


def _host(url: str) -> str:
    return (urlparse(url).netloc or "").lower()


def is_flow_url(url: str, cfg) -> bool:
    u = (url or "").lower()
    own = _host(cfg.flow_url)
    return any(h in u for h in FLOW_HOSTS) or (bool(own) and own in u)


def is_remover_url(url: str, cfg) -> bool:
    own = _host(cfg.remover_url)
    return bool(own) and own in (url or "").lower()


async def find_or_open(browser, context, cfg, kind: str, new_window: bool = False):
    match = is_flow_url if kind == "flow" else is_remover_url
    url = cfg.flow_url if kind == "flow" else cfg.remover_url
    for p in context.pages:
        if match(p.url, cfg) and not p.is_closed():
            return p
    if new_window:
        try:
            cdp = await browser.new_browser_cdp_session()
            async with context.expect_page(timeout=15000) as info:
                await cdp.send("Target.createTarget", {"url": url, "newWindow": True})
            page = await info.value
            await page.wait_for_load_state("domcontentloaded")
            return page
        except Exception as e:
            log.debug("new window failed (%s), using a tab", e)
    page = await context.new_page()
    await page.goto(url, wait_until="domcontentloaded")
    return page
